"""Exercise the final RelRAG cutover against an isolated Open WebUI database."""

import pytest
import pytest_asyncio
from open_webui.models.access_grants import AccessGrant
from open_webui.models.files import File, FileModel
from open_webui.models.knowledge import (
    Knowledge,
    KnowledgeDirectory,
    KnowledgeFile,
    KnowledgeModel,
    Knowledges,
)
from sqlalchemy import delete, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

DESTINATION = {'source': 'external', 'external': {'managed_storage': 'relrag_s3'}, 'read_only': False}
TIMES = {'created_at': 1, 'updated_at': 2}


@pytest_asyncio.fixture
async def database():
    engine = create_async_engine('sqlite+aiosqlite://')
    try:
        async with engine.begin() as conn:
            for model in (Knowledge, File, KnowledgeDirectory, KnowledgeFile, AccessGrant):
                await conn.run_sync(model.__table__.create)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            kb = Knowledge(id='kb', name='Source', user_id='owner', description='Keep', meta={'tag': 'a'}, **TIMES)
            file = File(
                id='doc',
                user_id='writer',
                filename='demo.txt',
                hash='text-hash',
                path='s3://bucket/upload',
                data={'content': 'original'},
                meta={'name': 'demo', 'relrag_managed': False},
                **TIMES,
            )
            directory = KnowledgeDirectory(id='folder', knowledge_id='kb', name='Folder', user_id='owner', **TIMES)
            link = KnowledgeFile(
                id='link', knowledge_id='kb', file_id='doc', directory_id='folder', user_id='writer', **TIMES
            )
            grant = AccessGrant(
                id='grant',
                resource_type='knowledge',
                resource_id='kb',
                principal_type='user',
                principal_id='reader',
                permission='read',
                created_at=1,
            )
            db.add_all([kb, file, directory, link, grant])
            await db.commit()
            old = FileModel.model_validate(file)
            new = old.model_copy(update={'path': 's3://bucket/blobs/new', 'meta': {'file_hash': 'new'}})
            yield db, KnowledgeModel.model_validate(kb), old, new
    finally:
        await engine.dispose()


async def test_cutover_preserves_owners_links_content_and_permissions(database):
    db, kb, old, new = database
    assert await Knowledges.migrate_to_relrag(kb, [old], [new], DESTINATION, db)
    db.expire_all()
    saved = await db.get(Knowledge, kb.id)
    assert saved.meta == {'tag': 'a', **DESTINATION} and saved.user_id == 'owner'
    result = await db.get(File, old.id)
    assert result.meta == {'name': 'demo', 'file_hash': 'new', 'relrag_managed': True}
    assert (result.path, result.data, result.hash, result.user_id) == (new.path, old.data, old.hash, 'writer')
    link = await db.get(KnowledgeFile, 'link')
    assert (link.file_id, link.directory_id, link.user_id) == ('doc', 'folder', 'writer')
    assert (await db.get(AccessGrant, 'grant')).principal_id == 'reader'


@pytest.mark.parametrize(
    'change',
    [
        update(Knowledge).values(name='Renamed'),
        update(Knowledge).values(meta={'source': 'external'}),
        update(File).values(data={'content': 'changed'}),
        update(File).values(user_id='new-owner'),
        update(File).values(hash='changed'),
        update(File).values(path='s3://bucket/other'),
        delete(KnowledgeFile),
    ],
)
async def test_reject_snapshot_changed_during_remote_indexing(database, change):
    db, kb, old, new = database
    await db.execute(change.execution_options(synchronize_session=False))
    await db.commit()
    assert not await Knowledges.migrate_to_relrag(kb, [old], [new], DESTINATION, db)
    assert not db.in_transaction()
    assert 'external' not in ((await db.get(Knowledge, kb.id)).meta or {})
    assert not (await db.get(File, old.id)).meta['relrag_managed']


async def test_another_base_may_have_finished_migrating_the_same_file(database):
    db, kb, old, new = database
    await db.execute(update(File).values(path=new.path, meta={**old.meta, 'file_hash': 'new', 'relrag_managed': True}))
    await db.commit()
    assert await Knowledges.migrate_to_relrag(kb, [old], [new], DESTINATION, db)


@pytest.mark.parametrize('invalid', [{'id': 'other'}, {'path': None}, {'meta': {}}])
async def test_incomplete_staging_keeps_native_binding(database, invalid):
    db, kb, old, new = database
    staged = new.model_copy(update=invalid)
    assert not await Knowledges.migrate_to_relrag(kb, [old], [staged], DESTINATION, db)
    assert not db.in_transaction()
    assert (await db.get(Knowledge, kb.id)).meta == kb.meta
    assert (await db.get(File, old.id)).path == old.path


async def test_empty_base_can_be_migrated(database):
    db, kb, _, _ = database
    await db.execute(delete(KnowledgeFile))
    await db.commit()
    assert await Knowledges.migrate_to_relrag(kb, [], [], DESTINATION, db)
    assert (await db.get(Knowledge, kb.id)).meta['external'] == DESTINATION['external']


async def test_sql_failure_rolls_back_both_records(database):
    db, kb, old, new = database
    await db.execute(text("CREATE TRIGGER fail BEFORE UPDATE ON knowledge BEGIN SELECT RAISE(ABORT, 'failed'); END"))
    await db.commit()
    with pytest.raises(IntegrityError):
        await Knowledges.migrate_to_relrag(kb, [old], [new], DESTINATION, db)
    assert not db.in_transaction()
    assert (await db.get(Knowledge, kb.id)).meta == kb.meta
    assert (await db.get(File, old.id)).path == old.path
