"""Restoring a retained ID requires current write access to the original KB."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from open_webui.models.access_grants import AccessGrant, AccessGrants
from open_webui.models.files import File
from open_webui.models.knowledge import Knowledge, KnowledgeDirectory, KnowledgeFile
from open_webui.retrieval import relrag_obo
from open_webui.retrieval.relrag_trash import RetainedFile
from open_webui.routers import knowledge
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
EDITOR = SimpleNamespace(id='new-editor', role='user')
FORM = knowledge.KnowledgeFileIdForm(file_id='original')
TIMES = {'created_at': 1, 'updated_at': 2}


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine = create_async_engine('sqlite+aiosqlite://')
    try:
        async with engine.begin() as conn:
            for model in (Knowledge, File, KnowledgeDirectory, KnowledgeFile, AccessGrant, RetainedFile):
                await conn.run_sync(model.__table__.create)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            for name in ('kb', 'other'):
                session.add(Knowledge(id=name, user_id='admin', name=name, description='test', **TIMES))
            session.add(
                RetainedFile(
                    file_id='original',
                    knowledge_id='kb',
                    expires_at=int(time.time()) + 1000,
                    snapshot=dict(
                        id='original',
                        user_id='uploader',
                        filename='test.txt',
                        path='s3://bucket/blobs/test',
                        meta={'relrag_managed': True},
                        **TIMES,
                    ),
                )
            )
            await session.commit()
            monkeypatch.setattr(knowledge, 'is_relrag_managed_knowledge', lambda kb: True)
            monkeypatch.setattr(knowledge, 'S3_BUCKET_NAME', 'bucket')
            monkeypatch.setattr(knowledge, 'require_relrag_connection', AsyncMock())
            monkeypatch.setattr(knowledge, 'check_knowledge_upload_limits', AsyncMock())
            monkeypatch.setattr(AccessGrants, 'has_access', AsyncMock(return_value=True))
            monkeypatch.setattr(relrag_obo, 'delete_relrag_file_reference', AsyncMock())
            await session.begin()
            yield session
    finally:
        await engine.dispose()


async def test_live_citation_probe_rechecks_read_permission_and_removal(monkeypatch):
    from open_webui.routers import files

    current = SimpleNamespace(user_id='owner', meta={'relrag_managed': True}, path='s3://bucket/blobs/test')
    monkeypatch.setattr(files, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(files, 'S3_BUCKET_NAME', 'bucket')
    monkeypatch.setattr(files.Files, 'get_file_by_id', AsyncMock(return_value=current))
    monkeypatch.setattr(files, 'has_access_to_file', AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(relrag_obo, 'get_relrag_file_view', AsyncMock(return_value={'status': 'ready'}))
    first = await files.citation_access('file', EDITOR, None)
    assert first.status_code == 204 and first.headers['cache-control'] == 'private, no-store'
    assert (await files.citation_access('file', EDITOR, None)).status_code == 404
    files.Files.get_file_by_id.return_value = None
    assert (await files.citation_access('file', SimpleNamespace(id='owner', role='admin'), None)).status_code == 404


async def test_new_editor_restores_same_file_into_exact_last_kb(db):
    await knowledge.restore_knowledge_file('kb', FORM, EDITOR, db)
    assert (await db.get(File, 'original')).user_id == 'uploader'
    assert (await db.scalar(select(KnowledgeFile))).knowledge_id == 'kb'
    assert not await db.get(RetainedFile, 'original')
    relrag_obo.delete_relrag_file_reference.assert_awaited_once_with(
        'original', EDITOR, mode='restore', knowledge_id='kb'
    )


@pytest.mark.parametrize('case', ['revoked', 'different', 'expired', 'offline'])
async def test_restore_fails_closed_without_resurrecting_file(db, case):
    if case == 'revoked':
        AccessGrants.has_access.return_value = False
    if case == 'expired':
        (await db.get(RetainedFile, 'original')).expires_at = 1
        await db.commit()
        await db.begin()
    if case == 'offline':
        relrag_obo.delete_relrag_file_reference.side_effect = RuntimeError('unavailable')
    with pytest.raises(HTTPException) as error:
        await knowledge.restore_knowledge_file('other' if case == 'different' else 'kb', FORM, EDITOR, db)
    assert error.value.status_code == {'revoked': 403, 'offline': 503}.get(case, 404)
    assert await db.get(RetainedFile, 'original')
    assert not await db.get(File, 'original')
    assert not await db.scalar(select(KnowledgeFile))
    if case != 'offline':
        relrag_obo.delete_relrag_file_reference.assert_not_awaited()
