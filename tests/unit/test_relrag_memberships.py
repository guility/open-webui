"""Read isolation, explicit deltas and global reset of managed knowledge bases."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from open_webui import config
from open_webui.internal import db as internal_db
from open_webui.models.knowledge import Knowledges
from open_webui.retrieval import relrag_memberships, relrag_obo
from open_webui.routers import retrieval
from sqlalchemy import text

from . import test_relrag_lifecycle, test_relrag_migration_db

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
state = test_relrag_lifecycle.state
database = test_relrag_migration_db.database
USER = test_relrag_lifecycle.USER


async def test_search_does_not_load_extracted_data_or_tolerate_missing_file(database, monkeypatch):
    db, kb, *_ = database
    monkeypatch.setattr(internal_db, 'DATABASE_ENABLE_SESSION_SHARING', True)
    # A File ORM fetch would decode this invalid JSON. ID/name projection must still work.
    await db.execute(text("UPDATE file SET data='{'"))
    assert await Knowledges.get_membership_file_names(kb.id, db) == {'doc': 'demo.txt'}
    assert await Knowledges.get_membership_file_names(kb.id, db, file_id='doc') == {'doc': 'demo.txt'}
    assert await Knowledges.get_membership_file_names(kb.id, db, file_id='not-a-member') == {}
    await db.execute(text("UPDATE knowledge_file SET file_id='dangling'"))
    sender = AsyncMock()
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', sender)
    with pytest.raises(ValueError, match='Incomplete'):
        await Knowledges.get_membership_file_names(kb.id, db=db)
    sender.assert_not_called()


@pytest.mark.parametrize('operation', [None, 'remove', 'add'])
async def test_write_requires_corresponding_acknowledgement(monkeypatch, operation):
    monkeypatch.setattr(config, 'RELRAG_S3_COLLECTION_ID', 'index')
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'https://gateway.test')
    monkeypatch.setattr(config, 'RELRAG_OBO_OAUTH_PROVIDER', 'test')
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda user: 'delegated')
    response = httpx.Response(
        200,
        json={'knowledge_id': 'kb', 'matched': 1, 'updated': 0, 'operation': operation},
        request=httpx.Request('PUT', 'https://gateway.test'),
    )
    monkeypatch.setattr(httpx.AsyncClient, 'put', AsyncMock(return_value=response))
    if operation == 'add':
        await relrag_memberships.change('kb', USER, 'add', ['file'])
    else:
        with pytest.raises(HTTPException) as error:
            await relrag_memberships.change('kb', USER, 'add', ['file'])
        assert error.value.status_code == 502


@pytest.mark.parametrize('offline', [True, False])
async def test_global_reset_detaches_only_managed_links_before_removing_the_catalog(state, monkeypatch, offline):
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    native = state.kb.model_copy(update={'id': 'other', 'meta': {}})
    monkeypatch.setattr(Knowledges, 'get_knowledge_bases', AsyncMock(return_value=[native, state.kb]))
    monkeypatch.setattr(Knowledges, 'get_membership_file_names', AsyncMock(return_value={'doc': 'demo.txt'}))
    monkeypatch.setattr(Knowledges, 'delete_all_knowledge', AsyncMock(return_value=True))
    monkeypatch.setattr(retrieval, 'publish_event', AsyncMock())
    monkeypatch.setattr(retrieval, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    admin = SimpleNamespace(role='admin', id=state.kb.user_id)
    file = SimpleNamespace(id='doc', path='s3://bucket/blobs/' + 'c' * 64, meta={'relrag_managed': True})
    state.links.update([('kb', 'doc'), ('shared', 'doc')])
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[file]))
    if offline:
        state.sync.side_effect = httpx.ReadTimeout('timeout')
        with pytest.raises(HTTPException) as error:
            await retrieval.reset_vector_db(None, admin, None)
        assert error.value.status_code == 504
        retrieval.ASYNC_VECTOR_DB_CLIENT.reset.assert_not_called()
        Knowledges.delete_all_knowledge.assert_not_called()
    else:
        await retrieval.reset_vector_db(None, admin, None)
        Knowledges.delete_all_knowledge.assert_awaited_once()
    state.sync.assert_awaited_once_with('kb', ['doc'], admin, operation='remove')


async def test_global_reset_treats_the_second_managed_base_as_last(state, monkeypatch):
    file = await test_relrag_lifecycle.upload(state, knowledge_id='kb')
    other = state.kb.model_copy(update={'id': 'other'})
    state.links.add(('other', file.id))
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(Knowledges, 'get_knowledge_bases', AsyncMock(return_value=[state.kb, other]))
    monkeypatch.setattr(
        Knowledges, 'get_knowledge_by_id', AsyncMock(side_effect=lambda id, **kw: state.kb if id == 'kb' else other)
    )
    monkeypatch.setattr(Knowledges, 'get_membership_file_names', AsyncMock(return_value={file.id: file.filename}))
    monkeypatch.setattr(Knowledges, 'get_files_by_id', AsyncMock(return_value=[file]))
    monkeypatch.setattr(Knowledges, 'delete_all_knowledge', AsyncMock(return_value=True))
    monkeypatch.setattr(retrieval, 'publish_event', AsyncMock())
    monkeypatch.setattr(retrieval, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    admin = SimpleNamespace(role='admin', id=state.kb.user_id)
    await retrieval.reset_vector_db(None, admin, state.db)
    state.sync.assert_awaited_once_with('kb', [file.id], admin, operation='remove')
    state.remote.assert_awaited_once_with(file.id, admin, mode='trash', knowledge_id='other', keep_blob=False)
    assert not state.links and file.id not in state.records
