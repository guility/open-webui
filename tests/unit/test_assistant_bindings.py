"""Reproduce stale file references without loading document contents or calling an LLM."""

import os
import secrets
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException

os.environ.setdefault('WEBUI_SECRET_KEY', secrets.token_hex(32))

from open_webui.internal import db as internal_db
from open_webui.models.access_grants import AccessGrant
from open_webui.models.files import File
from open_webui.models.groups import Group, GroupMember
from open_webui.models.knowledge import Knowledge, KnowledgeDirectory, KnowledgeFile
from open_webui.models.model_history import ModelHistory
from open_webui.models.models import Model
from open_webui.models.users import User
from open_webui.retrieval.assistant_bindings import count_dependencies, reconcile
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
ADMIN = SimpleNamespace(id='runner', role='admin')
SHA = '7' * 64
TIMES = dict(created_at=1, updated_at=2)
SOURCE = dict(type='file', id='old', knowledge_id='kb', name='Guide', file_hash=SHA, context='full')


def upload(file_id, kb='kb', digest=SHA):
    return [
        File(
            id=file_id,
            user_id='editor',
            filename='Guide',
            hash='text',
            meta={'file_hash': digest, 'relrag_managed': True},
            **TIMES,
        ),
        KnowledgeFile(id=file_id, file_id=file_id, knowledge_id=kb, user_id='editor', **TIMES),
    ]


def grant(kind, resource, principal):
    return AccessGrant(
        id=kind,
        resource_type=kind,
        resource_id=resource,
        principal_type='user',
        principal_id=principal,
        permission='read',
        created_at=1,
    )


@pytest_asyncio.fixture
async def db(monkeypatch):
    monkeypatch.setattr(internal_db, 'DATABASE_ENABLE_SESSION_SHARING', True)
    engine = create_async_engine('sqlite+aiosqlite://')
    async with engine.begin() as conn:
        for table in (
            User,
            Group,
            GroupMember,
            AccessGrant,
            ModelHistory,
            Model,
            Knowledge,
            File,
            KnowledgeDirectory,
            KnowledgeFile,
        ):
            await conn.run_sync(table.__table__.create)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            session.add_all(
                [
                    User(id='owner', name='Owner', role='user'),
                    Knowledge(id='kb', name='Manual', user_id='owner', description='', **TIMES),
                    Model(
                        id='bot',
                        name='Bot',
                        user_id='owner',
                        base_model_id='base',
                        version_id='v1',
                        meta={'knowledge': [SOURCE], 'hidden': True, 'custom': 'keep'},
                        params={'temperature': 0.2},
                        is_active=False,
                        **TIMES,
                    ),
                    *upload('new'),
                ]
            )
            await session.commit()
            yield session
    finally:
        await engine.dispose()


async def test_repair_is_scoped_versioned_and_idempotent(db):
    db.add_all([*upload('same-bytes-elsewhere', 'elsewhere'), *upload('different', digest='a' * 64)])
    db.add(Knowledge(id='elsewhere', name='Other', user_id='owner', description='', **TIMES))
    db.add_all([grant('knowledge', 'kb', '*'), grant('model', 'bot', '*')])
    await db.commit()
    # Even an incomplete extraction must not cause an ORM read of the full text.
    await db.execute(text("UPDATE file SET data='{'"))
    await db.commit()
    assert await count_dependencies(db, 'old') == 1
    report = await reconcile(db, ADMIN)
    assert report == {
        'checked': 1,
        'repaired': 1,
        'unresolved': 0,
        'items': [
            {
                'model_id': 'bot',
                'model_name': 'Bot',
                'file_id': 'old',
                'knowledge_id': 'kb',
                'reason': 'repaired',
                'candidate_ids': ['new'],
            }
        ],
    }
    db.expire_all()
    saved = await db.get(Model, 'bot')
    ref = saved.meta['knowledge'][0]
    assert ref['type'] == 'file' and ref['id'] == 'new' and ref['context'] == 'full'
    assert saved.meta['custom'] == 'keep' and saved.meta['hidden'] is True
    assert not saved.is_active and saved.params == {'temperature': 0.2} and saved.user_id == 'owner'
    history = await db.get(ModelHistory, saved.version_id)
    assert history.user_id == ADMIN.id and history.parent_id == 'v1'
    assert history.snapshot['meta']['knowledge'] == [ref]
    assert (await db.get(AccessGrant, 'model')).principal_id == '*'
    assert await count_dependencies(db, 'old') == 0
    assert await count_dependencies(db, 'new') == 1
    assert await reconcile(db, ADMIN) == {'checked': 1, 'repaired': 0, 'unresolved': 0, 'items': []}
    assert (await db.scalars(select(ModelHistory))).one().id == history.id


async def test_save_delete_reupload_and_reindex(db):
    from open_webui.routers.models import _verify_knowledge_file_access

    attachment = {'type': 'file', 'id': 'new', 'collection': {'id': 'kb'}, 'file_hash': 'e' * 64}
    await _verify_knowledge_file_access([attachment], ADMIN, db)
    assert attachment['file_hash'] == SHA and attachment['knowledge_id'] == 'kb'
    await db.execute(update(Model).values(meta={'knowledge': [attachment]}))
    await db.commit()
    assert await count_dependencies(db, 'new') == 1

    await db.execute(delete(KnowledgeFile).where(KnowledgeFile.file_id == 'new'))
    await db.execute(delete(File).where(File.id == 'new'))
    replacement, membership = upload('reuploaded')
    replacement.filename = 'renamed.docx'
    db.add_all([replacement, membership])
    await db.commit()
    assert (await reconcile(db, ADMIN))['repaired'] == 1
    assert await count_dependencies(db, 'new') == 0
    assert await count_dependencies(db, 'reuploaded') == 1
    link = (await db.get(Model, 'bot')).meta['knowledge'][0]
    assert link == {**attachment, 'id': 'reuploaded', 'name': 'renamed.docx'}


async def test_admin_owner_respects_disabled_access_bypass(db, monkeypatch):
    from open_webui import config

    monkeypatch.setattr(config, 'BYPASS_ADMIN_ACCESS_CONTROL', False)
    await db.execute(update(User).values(role='admin'))
    await db.execute(update(Knowledge).values(user_id='other'))
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['items'][0]['reason'] == 'denied' and result['repaired'] == 0


async def test_unrelated_candidates_are_not_suggested_for_legacy_bindings(db):
    no_digest = {'id': 'missing', 'type': 'file', 'knowledge_id': 'kb'}
    refs = [no_digest, {**no_digest, 'name': 'Guide'}, {**no_digest, 'hash': 'other text'}]
    await db.execute(update(Model).values(meta={'knowledge': refs}))
    other, membership = upload('other')
    other.filename, other.hash = 'Other', 'other text'
    db.add_all([other, membership])
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['repaired'] == 0
    assert [issue['candidate_ids'] for issue in result['items']] == [[], ['new'], ['other']]


@pytest.mark.parametrize(
    'mode,reason',
    [
        ('multiple', 'ambiguous'),
        ('different_hash', 'changed'),
        ('wrong_owner', 'denied'),
        ('wider_audience', 'denied'),
        ('private', 'denied'),
        ('untrusted', 'changed'),
    ],
)
async def test_never_expand_or_guess(db, mode, reason):
    if mode == 'multiple':
        db.add_all(upload('copy'))
    elif mode == 'different_hash':
        await db.execute(update(File).values(meta={'file_hash': 'b' * 64, 'relrag_managed': True}))
    elif mode == 'wrong_owner':
        await db.execute(update(Knowledge).values(user_id=ADMIN.id))
    elif mode == 'wider_audience':
        db.add(grant('model', 'bot', '*'))
    elif mode == 'private':
        await db.execute(update(File).values(meta={'file_hash': SHA, 'relrag_chat': True}))
    else:
        await db.execute(update(Model).values(meta={'knowledge': [{**SOURCE, 'collection': {'id': 'other'}}]}))
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['unresolved'] == 1 and not result['repaired']
    issue = result['items'][0]
    assert issue['reason'] == reason
    if mode == 'multiple':
        assert issue['candidate_ids'] == ['copy', 'new']
    assert (await db.get(Model, 'bot')).version_id == 'v1'
    assert (await db.scalars(select(ModelHistory))).all() == []


async def test_legacy_text_hash_is_only_a_hint_and_missing_collection_is_reported(db):
    attachments = [
        {'type': 'file', 'id': 'old', 'collection': {'id': 'kb'}, 'name': 'Guide', 'hash': 'text'},
        {'type': 'file', 'id': 'standalone'},
        {'type': 'file', 'id': 'new'},
        {'type': 'collection', 'id': 'gone'},
        {'type': 'collection', 'id': 'kb'},
        {'type': 'note', 'id': 'ignore'},
        None,
    ]
    await db.execute(update(Model).values(meta={'knowledge': attachments}))
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['checked'] == 5 and result['unresolved'] == 3
    issue, orphan, collection = result['items']
    assert issue['candidate_ids'] == ['new'] and issue['reason'] == 'changed'
    assert orphan['reason'] == 'missing' and not orphan['candidate_ids']
    assert collection['reason'] == 'missing' and collection['knowledge_id'] == 'gone'
    assert (await db.get(Model, 'bot')).meta['knowledge'] == attachments


async def test_history_failure_rolls_back_model(db):
    await db.execute(text("CREATE TRIGGER reject BEFORE INSERT ON model_history BEGIN SELECT RAISE(ABORT,'x'); END"))
    await db.commit()
    with pytest.raises(IntegrityError):
        await reconcile(db, ADMIN)
    assert (await db.get(Model, 'bot')).meta['knowledge'] == [SOURCE]


async def test_removed_membership_and_multiple_assistants_with_the_same_owner(db):
    db.add(File(id='old', filename='Original', user_id='owner', **TIMES))
    db.add(
        Model(
            id='second',
            user_id='owner',
            base_model_id='base',
            name='Other',
            params={},
            meta={'knowledge': [SOURCE, SOURCE]},
            **TIMES,
        )
    )
    db.add(
        Model(
            id='unrelated',
            user_id='owner',
            base_model_id='base',
            name='Other KB',
            params={},
            meta={'knowledge': [{'id': 'kb', 'type': 'collection'}], 'about': 'old'},
            **TIMES,
        )
    )
    await db.commit()
    assert await count_dependencies(db, 'old') == 2
    result = await reconcile(db, ADMIN)
    assert result['unresolved'] == 3 and result['repaired'] == 0
    assert all(issue['reason'] == 'changed' for issue in result['items'])
    assert await count_dependencies(db, 'new') == 0


@pytest.mark.parametrize(
    'extra',
    [
        {'file': {'id': 'unrelated'}},
        {'meta': {'file_hash': 'a' * 64}},
        {'file': {'meta': {'file_hash': 'b' * 64}}},
        {'hash': 'text', 'file': {'hash': 'different'}},
        {'hash': 'different'},
        {'file_hash': 'not-a-digest'},
    ],
)
async def test_conflicting_hints_are_not_authority(db, extra):
    await db.execute(update(Model).values(meta={'knowledge': [{**SOURCE, **extra}]}))
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['items'][0]['reason'] == 'changed'
    assert (await db.get(Model, 'bot')).version_id == 'v1'


async def test_legacy_snapshot_and_inherited_acl(db):
    legacy = {
        'type': 'file',
        'id': 'old',
        'collection': {'id': 'kb'},
        'file': {'id': 'old', 'meta': {'file_hash': SHA}, 'path': 'old path'},
    }
    await db.execute(update(Model).values(meta={'knowledge': [legacy]}))
    await db.execute(update(Knowledge).values(user_id='other'))
    permission = grant('knowledge', 'kb', 'parent')
    permission.principal_type = 'group'
    db.add_all(
        [
            Group(id='parent'),
            Group(id='child', parent_group_id='parent'),
            GroupMember(id='member', group_id='child', user_id='owner'),
            permission,
        ]
    )
    await db.commit()
    result = await reconcile(db, ADMIN)
    assert result['repaired'] == 1
    new = (await db.get(Model, 'bot')).meta['knowledge'][0]
    assert 'collection' not in new and 'file' not in new and new['knowledge_id'] == 'kb'


async def test_concurrent_model_edit_prevents_stale_repair(db, monkeypatch):
    get = db.get

    async def edit_before_lock(cls, key, **options):
        if cls is Model and options.get('with_for_update'):
            await db.execute(update(Model).values(version_id='newer').execution_options(synchronize_session=False))
        return await get(cls, key, **options)

    monkeypatch.setattr(db, 'get', edit_before_lock)
    with pytest.raises(HTTPException) as error:
        await reconcile(db, ADMIN)
    assert error.value.status_code == 409
    assert (await db.scalars(select(ModelHistory))).all() == []
