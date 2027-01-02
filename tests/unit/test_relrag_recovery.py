"""Resume only the unfinished stage under a fresh lease after a worker disappears."""

import asyncio
import json

import pytest
from fastapi import HTTPException
from open_webui.models.users import Users
from open_webui.retrieval import relrag_reindex_jobs as jobs
from open_webui.routers import knowledge

from .test_relrag_reindex_jobs import CURRENT, JOBS, PARAMS, REPORT, admin as admin, finished

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _slot():
    async with jobs.get_async_db() as db:
        return await db.get(jobs.ReindexSlot, 1)


async def _wait_released():
    async with asyncio.timeout(4):
        while (await _slot()).expires_at:
            await asyncio.sleep(0.01)


async def _finish_with_retries(admin, monkeypatch):
    monkeypatch.setattr(jobs, 'POLL_SECONDS', 0.01)
    async with jobs.monitor(admin.app):
        return await finished(admin)


@pytest.fixture
def managed(admin, monkeypatch):
    admin.cfg.provider = 'relrag'
    admin.cfg.connection_id = 'local'
    admin.cfg.private_available = True
    admin.cfg.collection_id = 'original'
    admin.cfg.selected_connection = lambda: {'id': 'local', 'provider': 'litellm'}
    monkeypatch.setattr(knowledge, 'RELRAG_MANAGED_STORAGE', True)
    return {**PARAMS, 'expected_provider': 'relrag', 'expected_connection_id': 'local'}


@pytest.mark.parametrize('mode', ['full', 'incremental'])
async def test_knowledge_only_survives_restart_without_touching_other_indexes(admin, managed, mode):
    report = {**REPORT, 'relrag_bases': 1, 'native_bases': 0, 'migrated_bases': 1}
    admin.files.side_effect = [asyncio.CancelledError(), report]
    accepted = await admin.client.post(JOBS, params={**managed, 'mode': mode, 'knowledge_only': True})
    assert accepted.status_code == 202
    await _wait_released()
    await jobs._recover(admin.app)
    result = await finished(admin)
    admin.metadata.assert_not_awaited()
    admin.memory.assert_not_awaited()
    assert result['id'] == accepted.json()['id'] and result['resumptions'] == 1
    assert result['mode'] == mode and result['knowledge_only'] is True
    assert result['status'] == 'completed' and result['stage'] == 'knowledge'
    assert result['report'] == report


@pytest.mark.parametrize('phase', ['knowledge', 'metadata', 'memories'])
async def test_worker_restart_continues_current_stage_only(admin, managed, phase):
    step = {'knowledge': admin.files, 'metadata': admin.metadata, 'memories': admin.memory}[phase]
    step.side_effect = [asyncio.CancelledError(), step.return_value]
    accepted = (
        await admin.client.post(
            JOBS, params={**managed, 'mode': 'incremental'}, headers={'Authorization': 'Bearer never-store'}
        )
    ).json()
    await _wait_released()
    orphan = await _slot()
    assert orphan.owner != accepted['id']
    assert 'test-identity' not in json.dumps(orphan.payload) and 'never-store' not in json.dumps(orphan.payload)
    public = (await admin.client.get(CURRENT)).json()
    assert public['status'] == 'running' and public['stage'] == phase
    assert public.keys() == accepted.keys() and 'admin-id' not in str(public)
    assert public['report'] is None
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 409
    assert (await admin.client.post('/reindex')).status_code == 409
    async with jobs.monitor(admin.app), jobs.monitor(admin.app), jobs.monitor(admin.app):
        result = await finished(admin)
    assert result['id'] == accepted['id'] and result['mode'] == 'incremental'
    assert result['resumptions'] == 1
    assert result['status'] == 'completed' and result['report'] == {**REPORT, 'memories': 3}
    assert (await _slot()).owner not in {orphan.owner, accepted['id']}
    assert not await jobs._update(orphan.owner, payload=orphan.payload)
    assert (await _slot()).payload == result
    for op in (admin.files, admin.metadata, admin.memory):
        assert op.await_count == (2 if op is step else 1)
        assert op.await_args.args[0].state.reindex_job.id == accepted['id']


@pytest.mark.parametrize('changed', ['deleted', 'archived', 'role', 'subject', 'provider', 'connection', 'private'])
async def test_expired_lease_rechecks_original_actor_and_destination(admin, changed):
    admin.files.side_effect = asyncio.CancelledError()
    await admin.client.post(JOBS, params=PARAMS)
    await _wait_released()
    async with jobs.get_async_db() as db:
        slot = await db.get(jobs.ReindexSlot, 1)
        slot.expires_at = 1
        await db.commit()
    if changed == 'deleted':
        Users.get_user_by_id.return_value = None
    elif changed == 'archived':
        admin.user.archived_at = 1
    elif changed == 'role':
        admin.user.role = 'user'
    elif changed == 'subject':
        admin.user.oauth['oidc']['sub'] = 'new-identity'
    elif changed == 'provider':
        admin.cfg.provider = 'relrag'
    elif changed == 'connection':
        admin.cfg.connection_id = 'other'
    else:
        admin.cfg.private_provider = 'relrag'
    await jobs._recover(admin.app)
    await _wait_released()
    data = await jobs.current()
    assert data.status == 'failed' and 'HTTP 4' in data.error
    admin.files.assert_awaited_once()
    admin.metadata.assert_not_called()


@pytest.mark.parametrize('code', [502, 503, 504, 400, 403, 404, 409, 429, 500])
async def test_only_retry_temporary_upstream_errors(admin, monkeypatch, code):
    monkeypatch.setattr(jobs, 'RETRY_DELAYS', (0.01, 0.02))
    admin.memory.side_effect = [HTTPException(code, 'private content'), admin.memory.return_value]
    await admin.client.post(JOBS, params=PARAMS)
    result = await _finish_with_retries(admin, monkeypatch)
    admin.files.assert_awaited_once()
    admin.metadata.assert_awaited_once()
    if code in (502, 503, 504):
        assert result['status'] == 'completed' and admin.memory.await_count == 2
    else:
        assert result['status'] == 'failed' and f'HTTP {code}' in result['error']
        assert 'private content' not in str(result)
        admin.memory.assert_awaited_once()


async def test_retry_budget_survives_restart(admin, monkeypatch):
    monkeypatch.setattr(jobs, 'RETRY_DELAYS', (0.01, 0.02))
    error = HTTPException(503, 'private content')
    admin.metadata.side_effect = [error, asyncio.CancelledError(), error, error]
    await admin.client.post(JOBS, params=PARAMS)
    await _wait_released()
    result = await _finish_with_retries(admin, monkeypatch)
    assert result['status'] == 'failed' and 'HTTP 503' in result['error']
    assert admin.metadata.await_count == 4
    admin.files.assert_awaited_once()
    admin.memory.assert_not_called()


async def test_backoff_prevents_early_dispatch_and_manual_takeover(admin, monkeypatch):
    monkeypatch.setattr(jobs, 'RETRY_DELAYS', (300,))
    admin.files.side_effect = HTTPException(502, 'private content')
    await admin.client.post(JOBS, params=PARAMS)
    await _wait_released()
    orphan = await _slot()
    await jobs._recover(admin.app)
    assert (await _slot()).owner == orphan.owner
    assert (await admin.client.post(JOBS, params=PARAMS)).status_code == 409
    assert (await admin.client.post('/memories/reindex')).status_code == 409
    assert 'private content' not in str(orphan.payload)
    admin.files.assert_awaited_once()


@pytest.mark.parametrize('changed', ['removed', 'collection', 'delegation'])
async def test_managed_target_is_validated_again_before_retry(admin, managed, monkeypatch, changed):
    monkeypatch.setattr(jobs, 'RETRY_DELAYS', ())
    admin.files.side_effect = asyncio.CancelledError()
    assert (await admin.client.post(JOBS, params=managed)).status_code == 202
    await _wait_released()
    if changed == 'removed':
        admin.cfg.selected_connection = lambda: None
    elif changed == 'collection':
        admin.cfg.collection_id = 'replaced'
    else:
        admin.cfg.private_available = False
    await jobs._recover(admin.app)
    result = await finished(admin)
    assert ('HTTP 409' if changed == 'collection' else 'HTTP 503') in result['error']
    admin.files.assert_awaited_once()


async def test_expired_worker_cannot_write_after_another_worker_finishes(admin):
    blocked = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    stale = asyncio.Event()

    async def first_attempt(request, **kwargs):
        blocked.set_result(asyncio.current_task())
        await release.wait()
        try:
            await jobs.progress(request, 1, 1)
        except HTTPException as error:
            assert error.status_code == 409
            stale.set()
            raise

    admin.files.side_effect = first_attempt
    accepted = (await admin.client.post(JOBS, params=PARAMS)).json()
    first = await asyncio.wait_for(blocked, timeout=3)
    try:
        async with jobs.get_async_db() as db:
            slot = await db.get(jobs.ReindexSlot, 1)
            slot.expires_at = 1
            await db.commit()
        admin.files.side_effect = None
        await asyncio.gather(*(jobs._recover(admin.app) for _ in range(4)))
        result = await finished(admin)
        assert result['id'] == accepted['id'] and result['status'] == 'completed'
    finally:
        release.set()
    await asyncio.wait_for(first, timeout=3)
    assert stale.is_set()
    assert (await _slot()).payload == result
    assert admin.files.await_count == 2
    admin.metadata.assert_awaited_once()
    admin.memory.assert_awaited_once()
