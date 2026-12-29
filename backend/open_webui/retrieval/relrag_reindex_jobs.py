"""Keep on upgrade. One durable admin operation across HTTP workers and browser reloads."""

import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from open_webui import config
from open_webui.internal.db import Base, get_async_db
from open_webui.models.users import Users
from open_webui.retrieval import relrag_private
from open_webui.runs import create_run
from open_webui.utils.auth import get_admin_user, is_verified_user
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import JSON, BigInteger, Column, Integer, String, update

router = APIRouter()
log = logging.getLogger(__name__)
LEASE_SECONDS = 90
POLL_SECONDS = 5
RETRY_DELAYS = (5, 15, 45)
INTERRUPTED = 'Reindexing was interrupted. Start again to retry.'
# Keep the binding audit through the metadata and memory checkpoints.
ReindexReport = dict[str, int | dict]


class ReindexSlot(Base):
    __tablename__ = 'knowledge_reindex_job'
    slot = Column(Integer, primary_key=True)
    owner = Column(String(36))
    expires_at = Column(BigInteger, nullable=False)
    payload = Column(JSON)


class Job(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    mode: Literal['full', 'incremental'] = 'full'
    knowledge_only: bool = False
    status: Literal['running', 'completed', 'failed'] = 'running'
    stage: Literal['knowledge', 'metadata', 'memories'] = 'knowledge'
    processed: int = 0
    total: int = 0
    resumptions: int = 0
    report: ReindexReport | None = None
    error: str | None = None


class Resume(BaseModel):
    """Internal checkpoint only. Never serialize the authenticated user or a request."""

    user_id: str
    identity: str
    choices: tuple[str, str | None, str]
    collection_id: str | None
    knowledge_report: ReindexReport | None = None
    retries: int = 0
    retry_at: float = 0


def _identity(user):
    # Relinking the same local account must not delegate work to a new OIDC subject.
    subjects = {
        name: (link.get('iss'), link.get('sub')) for name, link in (user.oauth or {}).items() if isinstance(link, dict)
    }
    value = json.dumps([config.RELRAG_OBO_OAUTH_PROVIDER, subjects], sort_keys=True)
    return hashlib.sha256(value.encode()).hexdigest()


def _payload(job, resume):
    data = job.model_dump()
    if job.status == 'running':
        data['_resume'] = resume.model_dump(mode='json')
    return data


async def _update(owner: str, *, previous: ReindexSlot | None = None, release=False, payload=None) -> bool:
    # Never let a stalled worker renew or overwrite a successor's result.
    now = int(time.time())
    stmt = update(ReindexSlot).where(ReindexSlot.slot == 1)
    if previous is not None:
        stmt = stmt.where(
            ReindexSlot.owner == previous.owner,
            ReindexSlot.expires_at == previous.expires_at,
            ReindexSlot.expires_at <= now,
        )
    else:
        stmt = stmt.where(ReindexSlot.owner == owner, ReindexSlot.expires_at > now)
    stmt = stmt.values(owner=owner, expires_at=0 if release else now + LEASE_SECONDS)
    if payload is not None:
        stmt = stmt.values(payload=payload)
    async with get_async_db() as db:
        result = await db.execute(stmt)
        await db.commit()
        return result.rowcount == 1


async def _available(*, recover=False):
    # A resumable job retains its slot through restarts and backoff. The following
    # UPDATE compares the old owner as well as expiry, even on databases without FOR UPDATE.
    async with get_async_db() as db:
        slot = await db.get(ReindexSlot, 1)
        if slot.expires_at > time.time():
            return None
        data = slot.payload or {}
        pending = data.get('status') == 'running' and '_resume' in data
        return slot if pending == recover else None


async def _claim(owner, payload=None):
    slot = await _available()
    if not slot or not await _update(owner, previous=slot, payload=payload):
        raise HTTPException(409, 'Knowledge reindexing is already in progress.')


async def _heartbeat(owner, task):
    # No database transaction stays open during remote work.
    while True:
        await asyncio.sleep(LEASE_SECONDS / 3)
        try:
            if await _update(owner):
                continue
        except Exception:
            log.error('Could not renew knowledge reindex lease %s', owner)
        task.cancel()
        return


@asynccontextmanager
async def _lease(owner, job=None, resume=None):
    heartbeat = asyncio.create_task(_heartbeat(owner, asyncio.current_task()))
    try:
        yield
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
        await _update(owner, release=True, payload=_payload(job, resume) if job else None)


async def reserve_inline(user=Depends(get_admin_user)):
    """Legacy HTTP calls also exclude concurrent background writers."""
    owner = str(uuid4())
    await _claim(owner)
    async with _lease(owner):
        yield


async def progress(request, processed, total):
    job = getattr(getattr(request, 'state', None), 'reindex_job', None)
    if job is None:
        return
    job.processed, job.total = processed, total
    if not await _update(request.state.reindex_owner, payload=_payload(job, request.state.reindex_resume)):
        raise HTTPException(409, INTERRUPTED)


async def _target(user, choices):
    from open_webui.routers import knowledge

    storage = await knowledge.get_knowledge_storage_config(user)
    if choices != (storage.provider, storage.connection_id, storage.private_provider):
        raise HTTPException(409, 'Storage settings changed. Reload and confirm the new destination.')
    if storage.provider == 'relrag':
        knowledge._managed_storage_metadata(storage)
    if 'relrag' in (storage.provider, storage.private_provider) and not storage.private_available:
        raise HTTPException(503, 'RelRAG delegation is not configured.')
    return storage.collection_id if storage.provider == 'relrag' else None


async def _execute(request, job, resume):
    from open_webui.routers import knowledge, memories

    user = await Users.get_user_by_id(resume.user_id)
    if (
        not is_verified_user(user)
        or user.id != resume.user_id
        or user.role != 'admin'
        or _identity(user) != resume.identity
    ):
        raise HTTPException(403, 'Reindex administrator changed.')
    if await _target(user, resume.choices) != resume.collection_id:
        raise HTTPException(409, 'Reindex collection changed.')
    provider, connection, private = resume.choices
    if job.stage == 'knowledge':
        async with get_async_db() as db:
            resume.knowledge_report = await knowledge.reindex_knowledge_files(
                request, user=user, db=db, report=True, expected_provider=provider, expected_connection_id=connection
            )
        # Keep on upgrade. Even after recovery a KB migration must not rebuild
        # the local metadata and memory indexes unless the admin requested it.
        if job.knowledge_only:
            job.report = resume.knowledge_report
            job.status = 'completed'
            return
        job.stage = 'metadata'
        await progress(request, 0, 0)
        return
    if job.stage == 'metadata':
        metadata = await knowledge.reindex_knowledge_base_metadata_embeddings(request, user=user)
        if metadata['success'] != metadata['total']:
            raise HTTPException(503, 'Incomplete knowledge metadata index.')
        job.stage = 'memories'
        await progress(request, 0, 1)
        return
    # The KB stage can take hours. Check the confirmed choice again and pin
    # it to this request so all users' memories use the same destination.
    if await relrag_private.get_provider() != private or await relrag_private.enabled(request) != (private == 'relrag'):
        raise HTTPException(409, 'Private storage changed.')
    memory = await memories.reindex_memories_from_vector_db(request, user=user)
    if not memory['status']:
        raise HTTPException(503, 'Incomplete memory index.')
    job.report = {**resume.knowledge_report, 'memories': memory['total_memories']}
    job.processed = job.total = 1
    job.status = 'completed'


async def _run(app, owner, job, resume):
    request = Request({'type': 'http', 'app': app, 'headers': [], 'state': {}})
    request.state.reindex_job = job
    request.state.reindex_owner = owner
    request.state.reindex_resume = resume
    # Cancellation leaves a resumable checkpoint. A hard crash is recovered after expiry.
    async with _lease(owner, job, resume):
        try:
            while job.status == 'running':
                await _execute(request, job, resume)
        except Exception as exc:
            # Persist only the status code, never upstream content or headers.
            code = exc.status_code if isinstance(exc, HTTPException) else 500
            if code in (502, 503, 504) and resume.retries < len(RETRY_DELAYS):
                resume.retry_at = time.time() + RETRY_DELAYS[resume.retries]
                resume.retries += 1
                log.warning('Reindex job %s will retry %s after HTTP %s', job.id, job.stage, code)
                return
            job.status, job.error = 'failed', f'Reindexing failed (HTTP {code}).'
            log.error('Reindex job %s failed at %s with HTTP %s', job.id, job.stage, code)


async def _recover(app):
    slot = await _available(recover=True)
    if not slot:
        return
    job = Job.model_validate(slot.payload)
    try:
        resume = Resume.model_validate(slot.payload['_resume'])
    except ValidationError:
        job.status, job.error = 'failed', INTERRUPTED
        await _update(str(uuid4()), previous=slot, release=True, payload=job.model_dump())
        return
    if resume.retry_at > time.time():
        return
    owner = str(uuid4())
    job.resumptions += 1
    if await _update(owner, previous=slot, payload=_payload(job, resume)):
        await create_run(None, _run(app, owner, job, resume), run_id=owner)


async def _watch(app, stop):
    """Run in each worker's lifespan. Only the SQL lease winner launches a retry."""
    while not stop.is_set():
        try:
            await _recover(app)
        except Exception:
            log.error('Could not check the knowledge reindex lease.')
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), POLL_SECONDS)


@asynccontextmanager
async def monitor(app):
    # Finish any in-flight SQL statement before closing the connection pool.
    stop = asyncio.Event()
    task = asyncio.create_task(_watch(app, stop))
    try:
        yield
    finally:
        stop.set()
        await task


@router.get('/reindex/jobs/current')
async def current(user=Depends(get_admin_user)) -> Job | None:
    async with get_async_db() as db:
        slot = await db.get(ReindexSlot, 1)
        if not slot.payload:
            return None
        job = Job.model_validate(slot.payload)
        if (
            job.status == 'running'
            and '_resume' not in slot.payload
            and (slot.expires_at <= time.time() or slot.owner != job.id)
        ):
            job.status, job.error = 'failed', INTERRUPTED
        return job


@router.post('/reindex/jobs', status_code=202)
async def start(
    request: Request,
    expected_provider: Literal['openwebui', 'relrag'],
    expected_private_provider: Literal['openwebui', 'relrag'],
    expected_connection_id: str | None = None,
    user=Depends(get_admin_user),
    mode: Literal['full', 'incremental'] = 'full',
    knowledge_only: bool = False,
) -> Job:
    choices = (expected_provider, expected_connection_id, expected_private_provider)
    collection = await _target(user, choices)
    if mode == 'incremental' and expected_provider != 'relrag':
        raise HTTPException(409, 'Incremental reindexing requires RelRAG storage.')
    if knowledge_only and expected_provider != 'relrag':
        raise HTTPException(409, 'Knowledge-only migration requires RelRAG storage.')
    resume = Resume(user_id=user.id, identity=_identity(user), choices=choices, collection_id=collection)
    job = Job(mode=mode, knowledge_only=knowledge_only)
    owner = str(uuid4())
    await _claim(owner, _payload(job, resume))
    await create_run(None, _run(request.app, owner, job.model_copy(), resume), run_id=owner)
    return job
