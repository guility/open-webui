"""Persisted chat documents belong to their owner and never enter the shared index."""

import base64
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, UploadFile

from .test_relrag_lifecycle import USER, state  # noqa: F401
from open_webui import config
from open_webui.retrieval import relrag_chat, relrag_private, utils
from open_webui.routers import files, retrieval
from open_webui.utils import files as media
from open_webui.utils.access_control import files as file_acl
from open_webui.tools import builtin
from open_webui.utils import middleware

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize('selected', ['relrag', 'openwebui'])
async def test_stale_local_memory_is_blocked_even_for_admin(monkeypatch, selected):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', False)
    monkeypatch.setattr(files.Config, 'get', AsyncMock(return_value=selected))
    allowed = await utils.filter_accessible_collections(
        {'user-memory-owner', 'UsER_memory_Owner', 'regular'}, SimpleNamespace(id='owner', role='admin')
    )
    assert allowed == {'regular'}


async def test_original_memory_collection_remains_available_before_opt_in(monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', False)
    monkeypatch.setattr(files.Config, 'get', AsyncMock(return_value=None))
    allowed = await utils.filter_accessible_collections(
        {'user-memory-owner', 'UsER_memory_Other'}, SimpleNamespace(id='owner', role='user')
    )
    assert allowed == {'user-memory-owner'}


async def test_no_private_upload_without_opt_in(state, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    monkeypatch.setattr(files.Config, 'get', AsyncMock(return_value=None))
    file = UploadFile(io.BytesIO(b'ordinary'), filename='plain.txt')
    await files.upload_file_handler(None, file, {'relrag_chat': True}, True, False, USER, db=object())
    assert not next(iter(state.records.values())).meta.get('relrag_chat')
    files.index_file.assert_awaited_once()


async def test_no_content_from_forged_or_foreign_chat_item(state):
    state.records['doc'] = SimpleNamespace(
        id='doc', user_id='another', meta={'relrag_chat': True}, data={'content': 'do not use'}
    )
    item = {'type': 'file', 'id': 'doc', 'context': 'full', 'file': {'data': {'content': 'forged'}}}
    sources = await utils.get_sources_from_items(None, [item], ['hint'], None, 3, None, 1, 0, 0, False, user=USER)
    assert sources == []


OWNER = {**vars(USER), 'last_active_at': 0, 'created_at': 0, 'updated_at': 0}
REQUEST = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
LOCATION = {'version': 1, 'type': 'pdf_page', 'page': 12}
PART = {'chunk_id': 'p12', 'content': 'result 42', 'location': LOCATION}


@pytest.fixture
def private(state, monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'RELRAG_PRIVATE_STORAGE', True)
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', 'x' * 32)
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'test')
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'http://gateway/relrag')
    monkeypatch.setattr(
        files.Config, 'get_many', AsyncMock(return_value={'rag.enable_hybrid_search': False, 'rag.top_k': 3})
    )
    monkeypatch.setattr(files.Config, 'get', AsyncMock(side_effect={'rag.bypass_embedding_and_retrieval': True}.get))
    original = tmp_path / 'original'
    original.write_bytes(b'document')
    monkeypatch.setattr(state.storage, 'get_file', Mock(return_value=str(original)))
    remote = AsyncMock(return_value={'status': 'ready', 'content': 'result 42'})
    monkeypatch.setattr(relrag_chat, 'private_request', remote)
    return remote


async def upload_document(state):
    file = UploadFile(io.BytesIO(b'document'), filename='file.pdf')
    result = await files.upload_file_handler(None, file, {'purpose': 'chat'}, True, False, USER, db=object())
    return state.records[result['id']]


async def test_switch_routes_new_uploads_and_preserves_previous_bindings(state, private, monkeypatch):
    settings = {relrag_private.STORAGE_CONFIG_KEY: 'openwebui'}
    monkeypatch.setattr(files.Config, 'get', AsyncMock(side_effect=settings.get))
    local = await upload_document(state)
    files.index_file.assert_awaited_once()
    private.assert_not_awaited()
    settings[relrag_private.STORAGE_CONFIG_KEY] = 'relrag'
    remote = await upload_document(state)
    assert not relrag_chat.is_private(local) and relrag_chat.is_private(remote)
    private.assert_awaited_once()
    settings[relrag_private.STORAGE_CONFIG_KEY] = 'openwebui'
    assert (await files.get_file_data_content_by_id(remote.id, USER, None))['content'] == 'result 42'
    assert private.await_args.args == (USER, 'GET', f'chat-files/{remote.id}')
    files.index_file.assert_awaited_once()


async def test_unavailable_private_storage_does_not_save_to_local_backend(state, private, monkeypatch):
    monkeypatch.setattr(config, 'RELRAG_OBO_HMAC_SECRET', None)
    with pytest.raises(HTTPException) as error:
        await upload_document(state)
    assert error.value.status_code == 503
    assert not state.records
    files.index_file.assert_not_awaited()
    private.assert_not_awaited()


async def test_missing_owner_fails_before_writing_document(state, private):
    user = SimpleNamespace(**{**OWNER, 'oauth': {}})
    file = UploadFile(io.BytesIO(b'document'), filename='private.txt')
    with pytest.raises(HTTPException) as error:
        await files.upload_file_handler(None, file, {'purpose': 'chat'}, True, False, user, db=object())
    assert error.value.status_code == 403
    assert not state.calls and not state.records
    files.index_file.assert_not_called()
    private.assert_not_called()


async def test_shared_index_denial_keeps_private_document(state, private):
    doc = await upload_document(state)
    doc.meta['relrag_managed'] = True
    state.links.add(('kb', doc.id))
    state.remote.side_effect = HTTPException(403, 'Denied')
    private.reset_mock()
    with pytest.raises(HTTPException) as error:
        await files.delete_file_by_id(None, doc.id, USER, None)
    assert error.value.status_code == 403
    state.remote.assert_awaited_once()
    private.assert_not_called()
    assert doc.id in state.records and ('kb', doc.id) in state.links


async def test_chat_upload_owner_views_and_delete(state, private):
    doc = await upload_document(state)
    assert state.calls == ['bucket'] and not state.links
    assert doc.meta['relrag_chat'] is True and doc.meta['relrag_managed'] is False
    assert doc.data == {'status': 'completed'}
    files.index_file.assert_not_called()
    path = f'chat-files/{doc.id}'
    private.assert_awaited_once_with(
        USER, 'PUT', path, json={'filename': 'file.pdf', 'content_base64': base64.b64encode(b'document').decode()}
    )
    assert await files.get_file_data_content_by_id(doc.id, USER, None) == {'content': 'result 42'}
    assert (await files.get_relrag_view(doc.id, 'status', USER, None))['status'] == 'ready'
    private.return_value = b'preview'
    assert (await files.get_relrag_view(doc.id, 'preview', USER, None)).body == b'preview'
    private.assert_awaited_with(USER, 'GET', path, params={'view': 'preview'}, binary=True)
    with pytest.raises(HTTPException) as immutable:
        await files.update_file_data_content_by_id(None, doc.id, files.ContentForm(content='new'), USER, None)
    assert immutable.value.status_code == 409
    private.side_effect = HTTPException(503, 'Unavailable')
    with pytest.raises(HTTPException) as blocked:
        await files.delete_file_by_id(None, doc.id, USER, None)
    assert blocked.value.status_code == 503 and doc.id in state.records
    private.side_effect = None
    private.return_value = {'status': True}
    await files.delete_file_by_id(None, doc.id, USER, None)
    private.assert_awaited_with(USER, 'DELETE', path)
    assert doc.id not in state.records
    files.ASYNC_VECTOR_DB_CLIENT.delete.assert_not_called()


async def test_explicit_full_document_preserves_text_and_anchors_across_windows(state, private):
    doc = await upload_document(state)
    text = 'start' + 'x' * 50_000 + '\n\nending'
    first = {**PART, 'start': 5, 'end': 50_005}
    last = {**PART, 'chunk_id': 'p13', 'start': 50_007, 'end': len(text), 'location': {**LOCATION, 'page': 13}}
    private.side_effect = [
        {'content': text},
        {'passages': [{**first, 'content': text[5:50_000]}]},
        {'passages': [{**first, 'content': text[50_000:50_005]}, {**last, 'content': 'ending'}]},
    ]
    result = await relrag_chat.retrieve(doc, USER, 'question', 1, full=True)
    assert ''.join(result['documents'][0]) == text
    assert [m['location']['page'] for m in result['metadatas'][0]] == [12, 13]
    private.assert_awaited_with(
        USER, 'GET', f'chat-files/{doc.id}', params={'view': 'passages', 'start': 50_000, 'end': len(text)}
    )


async def test_failed_chat_ingestion_keeps_original_and_reports_failure(state, private):
    private.side_effect = HTTPException(503, 'Unavailable')
    doc = await upload_document(state)
    assert doc.data == {'status': 'failed', 'error': 'Unavailable'}
    assert state.calls == ['bucket']
    files.index_file.assert_not_called()


@pytest.mark.parametrize('purpose', ['chat', None])
async def test_document_url_is_private_only_for_chat(state, private, monkeypatch, purpose):
    uploader = AsyncMock(return_value={'id': 'test', 'meta': {}})
    monkeypatch.setattr(files, 'upload_file_handler', uploader)
    monkeypatch.setattr(
        retrieval,
        '_fetch_url',
        AsyncMock(
            return_value={
                'kind': 'file',
                'filename': 'test.pdf',
                'data': b'file',
                'content_type': 'application/pdf',
            }
        ),
    )
    monkeypatch.setattr(retrieval.Config, 'get_many', AsyncMock(return_value={'rag.file.max_size': 1}))
    form = retrieval.ProcessUrlForm(url='https://example.org/test.pdf', purpose=purpose)
    await retrieval.process_url(REQUEST, form, process=True, user=USER)
    assert uploader.await_args.kwargs['metadata'].get('purpose') == purpose


async def test_private_attachments_cannot_be_reprocessed_locally(state, private, monkeypatch):
    doc = await upload_document(state)
    admin = SimpleNamespace(id='other', role='admin')
    monkeypatch.setattr(retrieval, 'publish_event', AsyncMock())
    monkeypatch.setattr(retrieval, 'save_docs_to_vector_db', Mock())
    monkeypatch.setattr(retrieval, 'has_duplicate_content', Mock(return_value=False))
    for user, code in [(admin, 404), (USER, 409)]:
        form = retrieval.ProcessFileForm(file_id=doc.id)
        with pytest.raises(HTTPException) as blocked:
            await retrieval.process_file(REQUEST, form, user=user, db=None)
        assert blocked.value.status_code == code
        batch = retrieval.BatchProcessFilesForm(files=[doc], collection_name='')
        response = await retrieval.process_files_batch(REQUEST, batch, user=user)
        assert not response.results and response.errors[0].file_id == doc.id
    retrieval.save_docs_to_vector_db.assert_not_called()


async def test_shared_chat_does_not_delegate_private_file(state, private, monkeypatch):
    doc = await upload_document(state)
    admin = SimpleNamespace(id='other', role='admin')
    monkeypatch.setattr(
        file_acl.Chats, 'get_shared_chat_ids_by_file_id', AsyncMock(return_value=['shared']), raising=False
    )
    monkeypatch.setattr(file_acl.Chats, 'get_accessible_chat_by_id', AsyncMock(return_value=True))
    assert not await file_acl.has_access_to_file(doc.id, 'read', admin, user_group_ids=set())
    assert await file_acl.has_access_to_file(doc.id, 'read', USER, user_group_ids=set())
    monkeypatch.setattr(media, 'Storage', state.storage)
    assert await media.get_image_base64_from_file_id(doc.id, admin) is None


@pytest.mark.parametrize('role', ['admin', 'user'])
async def test_private_read_never_uses_another_identity_or_shared_grant(state, private, role):
    doc = await upload_document(state)
    private.reset_mock()
    other = SimpleNamespace(**{**OWNER, 'role': role, 'id': 'foreign'})
    files.has_access_to_file.return_value = True
    for fetch in (
        files.get_file_by_id(doc.id, other, None),
        files.get_file_content_by_id(doc.id, other, None),
        files.get_file_data_content_by_id(doc.id, other, None),
        files.get_relrag_view(doc.id, 'preview', other, None),
        files.delete_file_by_id(None, doc.id, other, None),
    ):
        with pytest.raises(HTTPException) as blocked:
            await fetch
        assert blocked.value.status_code == 404
    assert not await builtin._get_accessible_chat_files([{'type': 'file', 'id': doc.id}], vars(other))
    private.assert_not_called()


def _slide(chunk, block, time, caption):
    return {
        'chunk_id': str(chunk),
        'content': f'[{time}] [Изображение: {caption}]',
        'score': 1 - chunk / 100,
        'location': {'type': 'text_block', 'version': 1, 'block': block, 'timecode': f'[{time}]'},
    }


@pytest.fixture
def ranked_slides():
    # Same ranks and block numbers as the failing attachment, with two extra distractors.
    return [
        _slide(6, 8, '00:11:42', 'VELVET 6014'),
        _slide(11, 12, '00:24:51', 'Повтор ORBIT 5482'),
        _slide(9, 10, '00:18:06', 'QUARTZ 3286'),
        _slide(2, 5, '00:03:17', 'Первая демонстрация ORBIT 5482'),
        _slide(5, 8, '00:11:42', 'Фрагмент VELVET 6014'),
        _slide(15, 16, '00:31:12', 'Отчёт для отдела за май'),
        {**PART, 'content': 'ORBIT 5482'},
    ]


SLIDES_QUESTION = 'Найди VELVET 6014, QUARTZ 3286 и ORBIT 5482. Для каждого приведи все его таймкоды.'


async def test_private_transcript_includes_first_and_repeated_slide_beyond_top_k(state, private, ranked_slides):
    doc = await upload_document(state)
    item = {'type': 'file', 'id': doc.id}
    private.reset_mock()
    private.side_effect = lambda *args, json: {'data': ranked_slides[: json['limit']]}

    sources = await utils.get_sources_from_items(
        REQUEST, [item], ['generated'], None, 3, None, 3, 0, 0, False, user=USER, original_query=SLIDES_QUESTION
    )

    private.assert_awaited_once()
    assert private.await_args.kwargs['json']['query'] == SLIDES_QUESTION
    (source,) = sources
    assert [m['location']['block'] for m in source['metadata']] == [8, 12, 10, 5]
    assert [m['chunk_id'] for m in source['metadata']] == ['6', '11', '9', '2']
    assert len({m['citation_key'] for m in source['metadata']}) == 4
    assert source['document'] == [s['content'] for s in ranked_slides[:4]]
    assert source['distances'] == [s['score'] for s in ranked_slides[:4]]


@pytest.mark.parametrize(('count', 'expected'), [(None, [8, 12, 10, 5]), (2, [8, 12]), (10, [8, 12, 10])])
async def test_transcript_tool_honors_explicit_limits(state, private, ranked_slides, count, expected):
    doc = await upload_document(state)
    private.side_effect = lambda *args, json: {'data': ranked_slides[: json['limit']]}
    result = await builtin.query_chat_files(
        SLIDES_QUESTION, count=count, __request__=REQUEST, __user__=OWNER, __files__=[{'type': 'file', 'id': doc.id}]
    )
    sources = middleware.get_citation_source_from_tool_result('query_chat_files', {}, result)
    assert [m['location']['block'] for s in sources for m in s['metadata']] == expected


async def test_normal_question_keeps_top_k_even_for_transcripts(state, private, ranked_slides):
    doc = await upload_document(state)
    private.side_effect = lambda *args, json: {'data': ranked_slides[: json['limit']]}
    result = await relrag_chat.retrieve(doc, USER, 'Что на слайде ORBIT 5482?', 3, expand_timecodes=True)
    assert private.await_args.kwargs['json']['limit'] == 3
    assert len(result['documents'][0]) == 3


async def test_unnamed_timestamps_keep_separate_blocks_and_ignore_invalid_locations(state, private, ranked_slides):
    doc = await upload_document(state)
    extra = [
        _slide(16, 17, '00:31:12', 'Another slide in the same second'),
        _slide(17, 18, 'invalid', 'Invalid time'),
        _slide(18, 19, '42:12', 'Another distinct appearance'),
    ]
    private.return_value = {'data': ranked_slides + extra}
    result = await relrag_chat.retrieve(doc, USER, 'List all timestamps', 3, expand_timecodes=True)
    assert [m['location']['block'] for m in result['metadatas'][0]] == [8, 12, 10, 5, 16, 17, 19]


async def test_timestamp_search_limits_candidates_and_respects_larger_top_k(state, private):
    doc = await upload_document(state)
    private.return_value = {'data': [_slide(i, i + 1, f'00:{i:02}:00', 'Demo') for i in range(40)]}
    for k, expected in [(3, 25), (30, 30)]:
        result = await relrag_chat.retrieve(doc, USER, 'Все отметки времени', k, expand_timecodes=True)
        assert private.await_args.kwargs['json']['limit'] == expected
        assert len(result['metadatas'][0]) == expected


async def test_time_question_with_untimed_document_keeps_original_budget(state, private):
    doc = await upload_document(state)
    private.return_value = {'data': [{**PART, 'chunk_id': str(i)} for i in range(9)]}
    result = await relrag_chat.retrieve(doc, USER, 'Все таймкоды', 3, expand_timecodes=True)
    assert [m['chunk_id'] for m in result['metadatas'][0]] == ['0', '1', '2']


async def test_transcript_keeps_matching_acronyms_but_not_unrelated_labels(state, private):
    doc = await upload_document(state)
    private.return_value = {
        'data': [
            _slide(1, 1, '00:01', 'ABC'),
            _slide(2, 2, '00:02', 'report for DEF'),
            _slide(3, 3, '00:03', 'abc'),
        ]
    }
    result = await relrag_chat.retrieve(doc, USER, 'All timestamps for ABC', 1, expand_timecodes=True)
    assert [m['location']['block'] for m in result['metadatas'][0]] == [1, 3]


async def test_inline_and_tool_citations_preserve_the_same_target_under_bypass(state, private):
    doc = await upload_document(state)
    item = {'type': 'file', 'id': doc.id, 'file': {'data': {'content': 'forged'}}}
    private.return_value = {'data': [{**PART, 'score': 0.92}]}
    sources = await utils.get_sources_from_items(
        REQUEST, [item], ['generated'], None, 3, None, 1, 0, 0, False, user=USER, original_query='question'
    )
    private.assert_awaited_with(USER, 'POST', f'chat-files/{doc.id}/search', json={'query': 'question', 'limit': 3})
    assert sources[0]['document'] == ['result 42']
    metadata = sources[0]['metadata'][0]
    assert metadata['location'] == LOCATION and metadata['file_id'] == doc.id
    args = dict(__request__=REQUEST, __user__=OWNER, __files__=[item])
    result = await builtin.query_chat_files('question', **args)
    assert middleware.get_citation_source_from_tool_result('query_chat_files', {}, result)[0]['metadata'] == [metadata]
    private.return_value = {'content': 'result 42', 'passages': [PART]}
    result = await builtin.view_file(doc.id, **args)
    assert middleware.get_citation_source_from_tool_result('view_file', {}, result)[0]['metadata'] == [metadata]
    assert 'result 42' in await builtin.grep_chat_files('42', **args)
    sources = await utils.get_sources_from_items(
        REQUEST, [{**item, 'context': 'full'}], ['question'], None, 3, None, 1, 0, 0, False, user=USER
    )
    assert sources[0]['document'] == ['result 42']
    private.side_effect = HTTPException(503, 'Unavailable')
    with pytest.raises(relrag_chat.KnowledgeSearchUnavailable):
        await builtin.query_chat_files('question', **args)


async def test_full_managed_files_keep_separate_citations_and_locations(monkeypatch):
    docs = {key: SimpleNamespace(id=key, filename='same.pdf', meta={'relrag_managed': True}) for key in ('a', 'b')}
    monkeypatch.setattr(utils.Files, 'get_file_by_id', AsyncMock(side_effect=docs.get))
    monkeypatch.setattr(utils.Config, 'get_many', AsyncMock(return_value={}))
    monkeypatch.setattr(
        utils.external, 'resolve_relrag_file_knowledge', AsyncMock(return_value=(True, SimpleNamespace(id='kb')))
    )
    monkeypatch.setattr(utils.relrag_obo, 'get_relrag_indexed_text', AsyncMock(return_value='Start end'))
    window = AsyncMock(
        return_value={
            'passages': [
                {**PART, 'start': 0, 'content': 'Start'},
                {**PART, 'start': 6, 'chunk_id': 'p13', 'content': 'end', 'location': {**LOCATION, 'page': 13}},
            ]
        }
    )
    monkeypatch.setattr(utils.relrag_obo, 'get_relrag_file_view', window)
    items = [{'type': 'file', 'id': key, 'context': 'full'} for key in docs]
    sources = await utils.get_sources_from_items(REQUEST, items, ['q'], None, 2, None, 1, 0, 0, False, user=USER)
    assert [s['document'] for s in sources] == [['Start ', 'end'], ['Start ', 'end']]
    assert [m['source'] for s in sources for m in s['metadata']] == ['kb:a:p12', 'kb:a:p13', 'kb:b:p12', 'kb:b:p13']
    assert [m['location']['page'] for s in sources for m in s['metadata']] == [12, 13, 12, 13]
    window.assert_awaited_with('b', USER, 'passages', window={'start': 0, 'end': 9, 'knowledge_id': 'kb'})
