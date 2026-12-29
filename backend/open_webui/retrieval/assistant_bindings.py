"""Port with Open WebUI's model history and knowledge reindex hooks on upgrade.

A model file attachment is a reference to one document. Even when a legacy
record embeds the parent collection, repairing it must never attach the KB.
"""

import re
import time
from collections import defaultdict

from fastapi import HTTPException
from open_webui import config
from open_webui.models.access_grants import AccessGrant
from open_webui.models.files import File
from open_webui.models.groups import user_group_memberships
from open_webui.models.knowledge import Knowledge, KnowledgeFile
from open_webui.models.model_history import ModelHistories, model_snapshot
from open_webui.models.models import Model
from open_webui.models.users import User
from sqlalchemy import String, cast, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession


async def count_dependencies(db: AsyncSession, file_id: str) -> int:
    """Do not disclose names of private assistants to a knowledge editor."""
    # The upstream ACL helper now only returns models owned by the file's
    # creator. Deletion warnings must cover every model, without granting reads.
    rows = await db.execute(
        select(Model.meta).where(Model.base_model_id.is_not(None), cast(Model.meta, String).contains(file_id))
    )
    return sum(any(ref['type'] == 'file' and ref['id'] == file_id for _, ref in _references(row)) for row in rows)


async def _readers(db, kind, resource_id):
    grants = select(AccessGrant.principal_type, AccessGrant.principal_id).where(
        AccessGrant.resource_type == kind, AccessGrant.resource_id == resource_id, AccessGrant.permission == 'read'
    )
    return set((await db.execute(grants.with_for_update())).all())


async def _can_restore(db, model, kb):
    # A direct attachment grants read access through the model itself. The
    # reindex administrator's privileges must never substitute for its owner's.
    role = await db.scalar(select(User.role).where(User.id == model.user_id))
    if role not in ('admin', 'user'):
        return False
    readers = await _readers(db, 'knowledge', kb.id)
    if ('user', '*') in readers:
        return True
    readers.add(('user', kb.user_id))
    bypass = role == 'admin' and config.BYPASS_ADMIN_ACCESS_CONTROL
    if not bypass and ('user', model.user_id) not in readers:
        memberships = user_group_memberships([model.user_id], include_inherited=True)
        groups = await db.scalars(select(memberships.c.group_id))
        if not any(('group', group) in readers for group in groups):
            return False
    readers.add(('user', model.user_id))
    return await _readers(db, 'model', model.id) <= readers


def _fields(value):
    return value if isinstance(value, dict) else {}


def _original_digest(item):
    """Read both compact and legacy snapshots without choosing between conflicting fields."""
    nested = _fields(item.get('file'))
    if nested.get('id', item['id']) != item['id']:
        return None
    if item.get('hash') and nested.get('hash', item['hash']) != item['hash']:
        return None
    sources = (item, nested, _fields(item.get('meta')), _fields(nested.get('meta')))
    values = [s['file_hash'] for s in sources if s.get('file_hash') is not None]
    if values and all(v == values[0] for v in values) and isinstance(values[0], str):
        return values[0] if re.fullmatch('[0-9a-f]{64}', values[0]) else None
    return None


async def _resolve(db, model, item, issue):
    kb_id = issue['knowledge_id']
    if not isinstance(kb_id, str) or not kb_id:
        return
    if item['type'] == 'collection':
        return
    if _fields(item.get('collection')).get('id', kb_id) != kb_id:
        issue['reason'] = 'changed'
        return
    digest = _original_digest(item)
    kb = await db.get(Knowledge, kb_id, with_for_update=bool(digest), populate_existing=True)
    if not kb:
        return
    if not await _can_restore(db, model, kb):
        issue['reason'] = 'denied'
        return

    return await _candidate(db, item, issue, digest)


async def _candidate(db, item, issue, digest):
    # Keep the lock set small. Only exact matches can be published, and
    # fetching File.data would deserialize large document extractions.
    query = (
        select(File.id, File.filename, File.hash, File.meta)
        .join(KnowledgeFile, File.id == KnowledgeFile.file_id)
        .where(KnowledgeFile.knowledge_id == issue['knowledge_id'])
        .order_by(File.id)
    )
    exact = []
    if digest:
        exact = (await db.execute(query.where(File.meta['file_hash'].as_string() == digest).with_for_update())).all()
    # Names, extracted-text hashes and single-file KBs are review hints only.
    prior_hash = item.get('hash') or _fields(item.get('file')).get('hash')
    candidates = exact
    if not candidates:
        hints = []
        if isinstance(item.get('name'), str) and item['name']:
            hints.append(File.filename == item['name'])
        if isinstance(prior_hash, str) and prior_hash:
            hints.append(File.hash == prior_hash)
        if hints:
            candidates = (await db.execute(query.where(or_(*hints)))).all()
        if not candidates:
            # Detect a single remaining document without loading a large KB.
            rows = (await db.execute(query.limit(2))).all()
            candidates = rows if len(rows) == 1 else []
    issue['candidate_ids'] = [f.id for f in candidates]
    if not candidates:
        return
    if len(candidates) > 1:
        issue['reason'] = 'ambiguous'
        return
    target = candidates[0]
    metadata = _fields(target.meta)
    if metadata.get('relrag_chat') and not metadata.get('relrag_managed'):
        issue.update(reason='denied', candidate_ids=[])
        return
    if (
        not exact
        or metadata.get('relrag_managed') is not True
        or (prior_hash and target.hash and prior_hash != target.hash)
    ):
        issue['reason'] = 'changed'
        return

    # Only retain an attachment's presentation options. Legacy file snapshots
    # may contain the old ID, path, owner or text, so never copy them forward.
    issue['reason'] = 'repaired'
    return {
        **{key: item[key] for key in ('context', 'description') if key in item},
        'type': 'file',
        'id': target.id,
        'knowledge_id': issue['knowledge_id'],
        'name': metadata.get('name') or target.filename,
        'file_hash': digest,
        'hash': target.hash,
    }


def _references(model):
    for index, item in enumerate(_fields(model.meta).get('knowledge') or []):
        if (
            isinstance(item, dict)
            and item.get('type') in ('file', 'collection')
            and isinstance(item.get('id'), str)
            and item['id']
        ):
            yield index, item


async def _save(db, model, refs, user):
    previous = (model.version_id, model.user_id, model.meta)
    model = await db.get(Model, model.id, with_for_update=True, populate_existing=True)
    if not model or previous != (model.version_id, model.user_id, model.meta):
        raise HTTPException(409, 'Assistant changed during reindexing.')
    # Use the same immutable history as the editor, without re-saving
    # unrelated model parameters, visibility or sharing grants.
    model.meta = {**model.meta, 'knowledge': refs}
    entry = ModelHistories.new_entry(
        model.id, model_snapshot(model), user.id, model.version_id, 'Restore knowledge file references'
    )
    db.add(entry)
    model.version_id = entry.id
    model.updated_at = int(time.time())


async def reconcile(db: AsyncSession, user) -> dict:
    """Audit current assistant bindings after indexing. No remote calls under row locks."""
    report = {'checked': 0, 'repaired': 0, 'unresolved': 0, 'items': []}
    try:
        if db.get_bind().dialect.name == 'sqlite' and not db.in_transaction():
            await db.execute(text('BEGIN IMMEDIATE'))
        assistants = (
            await db.scalars(
                select(Model)
                .where(Model.base_model_id.is_not(None), cast(Model.meta, String).contains('"knowledge"'))
                .order_by(Model.id)
                .execution_options(populate_existing=True)
            )
        ).all()
        references = [item for model in assistants for _, item in _references(model)]
        file_ids = {ref['id'] for ref in references if ref.get('type') == 'file'}
        kb_ids = {ref['id'] for ref in references if ref.get('type') == 'collection'}
        collections = set(await db.scalars(select(Knowledge.id).where(Knowledge.id.in_(kb_ids))))
        memberships = defaultdict(set)
        for file_id, kb_id in await db.execute(
            select(File.id, KnowledgeFile.knowledge_id)
            .outerjoin(KnowledgeFile, File.id == KnowledgeFile.file_id)
            .where(File.id.in_(file_ids))
        ):
            memberships[file_id].add(kb_id)
        for model in assistants:
            refs = list(_fields(model.meta).get('knowledge') or [])
            changed = False
            for index, item in _references(model):
                key = item['id']
                report['checked'] += 1
                is_file = item['type'] == 'file'
                kb_id = (item.get('knowledge_id') or _fields(item.get('collection')).get('id')) if is_file else key
                if not isinstance(kb_id, str):
                    kb_id = None
                present = key in memberships if is_file else key in collections
                if present and (not is_file or not kb_id or kb_id in memberships[key]):
                    continue
                issue = {
                    'model_id': model.id,
                    'model_name': model.name,
                    'file_id': key if is_file else '',
                    'knowledge_id': kb_id,
                    'reason': 'changed' if present else 'missing',
                    'candidate_ids': [],
                }
                # Detaching an existing file may be intentional. Report it without redirecting access.
                replacement = None if present else await _resolve(db, model, item, issue)
                if replacement:
                    refs[index] = replacement
                    changed = True
                report['repaired' if replacement else 'unresolved'] += 1
                report['items'].append(issue)

            if changed:
                await _save(db, model, refs, user)
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return report
