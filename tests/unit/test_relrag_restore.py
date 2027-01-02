"""Restoring a retained ID requires current write access to the original KB."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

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


@pytest.mark.parametrize('move', [False, True])
async def test_directory_http_preserves_other_knowledge_and_allows_restore_to_parent(db, monkeypatch, move):
    import httpx
    from fastapi import FastAPI
    from open_webui.internal import db as database

    monkeypatch.setattr(database, 'DATABASE_ENABLE_SESSION_SHARING', True)
    monkeypatch.setattr(knowledge, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(knowledge, 'publish_event', AsyncMock())
    monkeypatch.setattr(knowledge.Storage, 'delete_file', Mock())
    monkeypatch.setattr(relrag_obo, 'sync_relrag_knowledge_memberships', AsyncMock())
    until = int(time.time()) + 45 * 86400
    relrag_obo.delete_relrag_file_reference.return_value = until
    for name, parent in [('parent', None), ('folder', 'parent'), ('nested', 'folder')]:
        db.add(KnowledgeDirectory(id=name, knowledge_id='kb', name=name, parent_id=parent, user_id='uploader', **TIMES))
    for name in ('last', 'shared', 'sibling'):
        db.add(
            File(
                id=name,
                user_id='uploader',
                filename=f'{name}.txt',
                path=f's3://bucket/blobs/{name}',
                meta={'relrag_managed': True},
                **TIMES,
            )
        )
    for base, file_id, folder in (
        ('kb', 'last', 'nested'),
        ('kb', 'shared', 'folder'),
        ('other', 'shared', None),
        ('kb', 'sibling', 'parent'),
    ):
        db.add(
            KnowledgeFile(
                id=f'{base}-{file_id}',
                knowledge_id=base,
                file_id=file_id,
                directory_id=folder,
                user_id='uploader',
                **TIMES,
            )
        )
    await db.commit()

    async def links():
        db.expire_all()
        return set(
            (
                await db.execute(select(KnowledgeFile.knowledge_id, KnowledgeFile.file_id, KnowledgeFile.directory_id))
            ).all()
        )

    app = FastAPI()
    app.include_router(knowledge.router, prefix='/api/v1/knowledge')
    app.dependency_overrides[knowledge.get_async_session] = lambda: db
    app.dependency_overrides[knowledge.get_verified_user] = lambda: EDITOR
    prefix = '/api/v1/knowledge/kb'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.delete(f'{prefix}/dirs/folder/delete', params={'move_files': move})
        assert response.status_code == 200 and response.json()['status'] is True
        assert set(response.json()['file_ids']) == (set() if move else {'last', 'shared'})
        assert set(await db.scalars(select(KnowledgeDirectory.id))) == {'parent'}
        kept = {('other', 'shared', None), ('kb', 'sibling', 'parent')}
        if move:
            assert await links() == kept | {('kb', 'last', 'parent'), ('kb', 'shared', 'parent')}
            relrag_obo.delete_relrag_file_reference.assert_not_awaited()
            relrag_obo.sync_relrag_knowledge_memberships.assert_not_awaited()
            assert not await db.get(RetainedFile, 'last')
            return

        assert await links() == kept
        assert not await db.get(File, 'last')
        assert await db.get(File, 'shared')
        assert (await db.get(RetainedFile, 'last')).expires_at == until
        relrag_obo.delete_relrag_file_reference.assert_awaited_once_with(
            'last', EDITOR, mode='trash', knowledge_id='kb', keep_blob=False
        )
        relrag_obo.sync_relrag_knowledge_memberships.assert_awaited_once_with(
            'kb', ['shared'], EDITOR, operation='remove'
        )
        response = await client.post(f'{prefix}/file/restore', json={'file_id': 'last', 'directory_id': 'parent'})
        assert response.status_code == 200
        assert await links() == kept | {('kb', 'last', 'parent')}
        assert not await db.get(RetainedFile, 'last')
        assert (await db.get(File, 'last')).user_id == 'uploader'


async def test_final_kb_delete_checks_concurrent_upload_before_revoking_access(db, monkeypatch):
    from open_webui.models import knowledge as model

    revoke = AsyncMock()
    monkeypatch.setattr(AccessGrants, 'revoke_all_access', revoke)
    monkeypatch.setattr(model, 'delete_resource_comments', AsyncMock(return_value=set()))
    monkeypatch.setattr(model, 'emit_changes', AsyncMock())
    db.add(File(id='late', user_id='uploader', filename='late.txt', **TIMES))
    db.add(KnowledgeFile(id='link', knowledge_id='kb', file_id='late', user_id='uploader', **TIMES))
    await db.flush()
    with pytest.raises(model.KnowledgeMembershipChanged):
        await model.Knowledges.delete_knowledge_by_id('kb', db=db, require_empty=True)
    revoke.assert_not_called()
    assert await db.get(Knowledge, 'kb') and await db.get(KnowledgeFile, 'link')
    await db.delete(await db.get(KnowledgeFile, 'link'))
    await db.flush()
    assert await model.Knowledges.delete_knowledge_by_id('kb', db=db, require_empty=True)
    revoke.assert_awaited_once_with('knowledge', 'kb', db=db, commit=False)
    db.expire_all()
    assert not await db.get(Knowledge, 'kb')
    assert await db.get(Knowledge, 'other')
