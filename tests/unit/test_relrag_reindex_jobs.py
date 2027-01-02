"""Local HTTP and SQL checks for the admin-only background reindex."""

import asyncio
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from open_webui.models.config import Config
from open_webui.models.files import File
from open_webui.models.knowledge import Knowledge, KnowledgeFile
from open_webui.models.models import Model
from open_webui.models.users import Users
from open_webui.retrieval import relrag_reindex_jobs as jobs
from open_webui.routers import knowledge, memories
from open_webui.utils.auth import get_current_user
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

JOBS = '/reindex/jobs'
CURRENT = JOBS + '/current'
PARAMS = {'expected_provider': 'openwebui', 'expected_private_provider': 'openwebui'}
REPORT = {'relrag_bases': 0, 'native_bases': 1, 'relrag_files': 0, 'migrated_bases': 0, 'skipped': 0}


@pytest_asyncio.fixture
async def admin(monkeypatch, tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/index.db')
    migration = import_module('open_webui.migrations.versions.ca03b5647119_add_knowledge_reindex_job')

    def migrate(conn, direction):
        with Operations.context(MigrationContext.configure(conn)):
            direction()

    async with engine.begin() as conn:
        await conn.run_sync(migrate, migration.upgrade)
        await conn.run_sync(Config.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(jobs, 'get_async_db', sessions)
    monkeypatch.setattr(jobs.relrag_private, 'get_provider', AsyncMock(return_value='openwebui'))
    monkeypatch.setattr(jobs.relrag_private, 'enabled', AsyncMock(return_value=False))
    app = FastAPI()
    app.include_router(knowledge.router)
    app.include_router(memories.router, prefix='/memories')
    user = SimpleNamespace(id='admin-id', role='admin', archived_at=None, oauth={'oidc': {'sub': 'test-identity'}})
    monkeypatch.setattr(Users, 'get_user_by_id', AsyncMock(return_value=user))
    app.dependency_overrides[get_current_user] = lambda: user
    cfg = SimpleNamespace(provider='openwebui', connection_id=None, private_provider='openwebui')
    monkeypatch.setattr(knowledge, 'get_knowledge_storage_config', AsyncMock(return_value=cfg))
    original_files = knowledge.reindex_knowledge_files
    original_metadata = knowledge.reindex_knowledge_base_metadata_embeddings
    files = AsyncMock(return_value=REPORT.copy())
    metadata = AsyncMock(return_value={'total': 1, 'success': 1})
    memory = AsyncMock(return_value={'status': True, 'total_memories': 3})
    monkeypatch.setattr(knowledge, 'reindex_knowledge_files', files)
    monkeypatch.setattr(knowledge, 'reindex_knowledge_base_metadata_embeddings', metadata)
    monkeypatch.setattr(memories, 'reindex_memories_from_vector_db', memory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            user=user,
            cfg=cfg,
            files=files,
            metadata=metadata,
            memory=memory,
            original_files=original_files,
            original_metadata=original_metadata,
        )
    async with engine.begin() as conn:
        await conn.run_sync(migrate, migration.downgrade)
    await engine.dispose()


async def test_admin_only(admin):
    admin.user.role = 'user'
    assert (await admin.client.get(CURRENT)).status_code == 401
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 401
    admin.files.assert_not_called()


async def finished(admin):
    async with asyncio.timeout(10):
        while True:
            data = (await admin.client.get(CURRENT)).json()
            if data['status'] != 'running':
                return data
            await asyncio.sleep(0.01)


async def test_job_persists_and_competing_workers_cannot_claim(admin):
    report = {
        **REPORT,
        'assistant_bindings': {
            'checked': 2,
            'repaired': 0,
            'unresolved': 1,
            'items': [
                {
                    'model_id': 'bot',
                    'model_name': 'Handbook',
                    'file_id': 'gone',
                    'knowledge_id': 'kb',
                    'reason': 'ambiguous',
                    'candidate_ids': ['a', 'b'],
                }
            ],
        },
    }
    assert (await admin.client.get(CURRENT)).json() is None
    entered, release = asyncio.Event(), asyncio.Event()

    async def files(request, **kwargs):
        assert kwargs['user'] is admin.user and kwargs['report']
        assert 'authorization' not in request.headers
        await jobs.progress(request, 1, 2)
        entered.set()
        await release.wait()
        return report.copy()

    admin.files.side_effect = files
    try:
        starts = await asyncio.gather(
            *[admin.client.post(JOBS, params=PARAMS, headers={'Authorization': 'Bearer dummy'}) for _ in range(3)]
        )
        assert sorted(response.status_code for response in starts) == [202, 409, 409]
        accepted = next(response.json() for response in starts if response.status_code == 202)
        await asyncio.wait_for(entered.wait(), 3)
        async with jobs.get_async_db() as db:
            await Config.upsert({'knowledge.default_storage': {'provider': 'openwebui'}}, db=db)
            await db.commit()
        progress = (await admin.client.get(CURRENT)).json()
        assert progress == {**accepted, 'processed': 1, 'total': 2}
        assert (await admin.client.post('/reindex')).status_code == 409
        assert (await admin.client.post('/metadata/reindex')).status_code == 409
        assert (await admin.client.post('/memories/reindex')).status_code == 409
        admin.memory.assert_not_called()
    finally:
        release.set()
    result = await finished(admin)
    assert result == {
        'id': accepted['id'],
        'mode': 'full',
        'knowledge_only': False,
        'status': 'completed',
        'stage': 'memories',
        'processed': 1,
        'total': 1,
        'resumptions': 0,
        'report': {**report, 'memories': 3},
        'error': None,
    }
    admin.files.assert_awaited_once()
    admin.metadata.assert_awaited_once()
    admin.memory.assert_awaited_once()
    assert admin.memory.await_args.kwargs['user'] is admin.user


@pytest.mark.parametrize('options', [{'mode': 'incremental'}, {'knowledge_only': True}])
async def test_relrag_options_require_managed_storage(admin, options):
    response = await admin.client.post(JOBS, params={**PARAMS, **options})
    assert response.status_code == 409
    assert (await admin.client.get(CURRENT)).json() is None
    admin.files.assert_not_awaited()


@pytest.mark.parametrize('field', ['expected_provider', 'expected_private_provider', 'expected_connection_id'])
async def test_change_needs_fresh_confirmation(admin, field):
    result = await admin.client.post(JOBS, params={**PARAMS, field: 'relrag'})
    assert result.status_code == 409
    admin.files.assert_not_called()
    assert (await admin.client.get(CURRENT)).json() is None


@pytest.mark.parametrize('stage', ['knowledge', 'metadata', 'memories'])
async def test_failure_is_safe_and_retry_is_explicit(admin, stage, monkeypatch):
    monkeypatch.setattr(jobs, 'RETRY_DELAYS', ())
    if stage == 'knowledge':
        admin.files.side_effect = RuntimeError('private payload')
    if stage == 'metadata':
        admin.metadata.return_value = {'success': 1, 'total': 2}
    if stage == 'memories':
        jobs.relrag_private.get_provider.return_value = 'relrag'
    accepted = await admin.client.post(JOBS, params=PARAMS)
    assert accepted.status_code == 202
    failed = await finished(admin)
    assert failed['status'] == 'failed' and failed['stage'] == stage
    assert failed['report'] is None and failed['error'] and 'private payload' not in str(failed)
    admin.memory.assert_not_called()
    admin.files.side_effect = None
    admin.metadata.return_value = {'success': 1, 'total': 1}
    jobs.relrag_private.get_provider.return_value = 'openwebui'
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 202
    result = await finished(admin)
    assert result['status'] == 'completed' and result['id'] != failed['id']


async def test_expired_worker_cannot_overwrite_retried_job(admin):
    abandoned = jobs.Job()
    await jobs._claim(abandoned.id, abandoned.model_dump(exclude={'mode'}))
    async with jobs.get_async_db() as db:
        row = await db.get(jobs.ReindexSlot, 1)
        row.expires_at = 1
        await db.commit()
    old = (await admin.client.get(CURRENT)).json()
    assert old['status'] == 'failed' and old['error'] == jobs.INTERRUPTED
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 202
    assert not await jobs._update(abandoned.id, payload=abandoned.model_dump())
    assert (await finished(admin))['status'] == 'completed'


async def test_real_knowledge_and_metadata_stages(admin, monkeypatch):
    async with jobs.get_async_db() as db:
        conn = await db.connection()
        for table in (Model, Knowledge, File, KnowledgeFile):
            await conn.run_sync(table.__table__.create)
        db.add(
            Model(
                id='bot',
                user_id='owner',
                name='Guide',
                base_model_id='base',
                params={},
                meta={'knowledge': [{'type': 'file', 'id': 'gone'}]},
                created_at=1,
                updated_at=1,
            )
        )
        await db.commit()
    monkeypatch.setattr(knowledge, 'reindex_knowledge_files', admin.original_files)
    monkeypatch.setattr(knowledge, 'reindex_knowledge_base_metadata_embeddings', admin.original_metadata)
    settings = {
        knowledge.KNOWLEDGE_STORAGE_CONFIG_KEY: {'provider': 'openwebui'},
        'rag.bypass_embedding_and_retrieval': False,
    }
    monkeypatch.setattr(knowledge.Config, 'get', AsyncMock(side_effect=settings.get))
    monkeypatch.setattr(knowledge, '_get_external_connections', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'ASYNC_VECTOR_DB_CLIENT', AsyncMock())
    monkeypatch.setattr(knowledge, 'publish_event', AsyncMock())
    kb = SimpleNamespace(id='kb', name='Test', description='', meta={})
    monkeypatch.setattr(knowledge.Knowledges, 'get_knowledge_bases', AsyncMock(return_value=[kb]))
    monkeypatch.setattr(knowledge.Knowledges, 'get_file_ids_by_id', AsyncMock(return_value=[]))
    monkeypatch.setattr(knowledge, 'embed_knowledge_base_metadata', AsyncMock(return_value=True))
    progress = AsyncMock(wraps=jobs.progress)
    monkeypatch.setattr(jobs, 'progress', progress)
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 202
    job = await finished(admin)
    assert job['report'] == {
        **REPORT,
        'memories': 3,
        'assistant_bindings': {
            'checked': 1,
            'repaired': 0,
            'unresolved': 1,
            'items': [
                {
                    'model_id': 'bot',
                    'model_name': 'Guide',
                    'file_id': 'gone',
                    'knowledge_id': None,
                    'reason': 'missing',
                    'candidate_ids': [],
                }
            ],
        },
    }
    counts = [record.args[1:] for record in progress.await_args_list]
    assert counts.count((1, 1)) == 2
    knowledge.embed_knowledge_base_metadata.assert_awaited_once()


async def test_heartbeat_loss_stops_worker_and_allows_recovery(admin, monkeypatch):
    entered = asyncio.Event()

    async def wait_for_cancellation(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    admin.files.side_effect = wait_for_cancellation
    refresh = jobs._update

    async def lose_heartbeat(owner, **kwargs):
        if not kwargs:
            return False
        return await refresh(owner, **kwargs)

    monkeypatch.setattr(jobs, '_update', lose_heartbeat)
    monkeypatch.setattr(jobs, 'LEASE_SECONDS', 3)
    accepted = await admin.client.post(JOBS, params=PARAMS)
    assert accepted.status_code == 202
    await asyncio.wait_for(entered.wait(), 3)
    async with asyncio.timeout(5):
        while True:
            async with jobs.get_async_db() as db:
                if (await db.get(jobs.ReindexSlot, 1)).expires_at == 0:
                    break
            await asyncio.sleep(0.02)
    admin.metadata.assert_not_called()
    admin.memory.assert_not_called()
    admin.files.side_effect = None
    await jobs._recover(admin.app)
    recovered = await finished(admin)
    assert recovered['status'] == 'completed' and recovered['id'] == accepted.json()['id']
