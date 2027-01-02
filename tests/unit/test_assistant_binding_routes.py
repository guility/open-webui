"""The file dependency check shares the removal ACL. Binding hints are server-owned."""

import os
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

os.environ.setdefault('WEBUI_SECRET_KEY', secrets.token_hex(32))

from open_webui.retrieval import assistant_bindings
from open_webui.routers import knowledge, models

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
USER = SimpleNamespace(role='user', id='editor')
ADMIN = SimpleNamespace(role='admin', id='admin')


@pytest.mark.parametrize('write, member, expected', [(False, True, 403), (True, False, 404), (True, True, 200)])
async def test_dependencies_only_for_writable_members(monkeypatch, write, member, expected):
    app = FastAPI()
    app.include_router(knowledge.router)
    app.dependency_overrides[knowledge.get_verified_user] = lambda: USER
    db = AsyncMock()
    app.dependency_overrides[knowledge.get_async_session] = lambda: db
    kb = SimpleNamespace(id='kb', user_id='owner', meta={})
    monkeypatch.setattr(knowledge.Knowledges, 'get_knowledge_by_id', AsyncMock(return_value=kb))
    monkeypatch.setattr(knowledge.AccessGrants, 'has_access', AsyncMock(return_value=write))
    monkeypatch.setattr(knowledge.Knowledges, 'has_file', AsyncMock(return_value=member))
    count = AsyncMock(return_value=2)
    monkeypatch.setattr(assistant_bindings, 'count_dependencies', count)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/kb/file/doc/dependencies')
    assert response.status_code == expected
    if expected == 200:
        assert response.json() == {'count': 2}
        count.assert_awaited_once_with(db, 'doc')
    else:
        count.assert_not_awaited()


@pytest.mark.parametrize('user', [USER, ADMIN])
async def test_save_uses_actual_parent_and_digest(monkeypatch, user):
    doc = SimpleNamespace(id='doc', hash='text', meta={'file_hash': '7' * 64})
    monkeypatch.setattr(models.Files, 'get_file_metadatas_by_ids', AsyncMock(return_value=[doc]))
    monkeypatch.setattr(models, 'has_access_to_file', AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge.Knowledges, 'has_file', AsyncMock(return_value=True))
    item = {'type': 'file', 'id': 'doc', 'collection': {'id': 'kb'}, 'file_hash': '0' * 64}
    db = AsyncMock()
    await models._verify_knowledge_file_access([item], user, db)
    assert item['knowledge_id'] == 'kb' and item['file_hash'] == '7' * 64 and item['hash'] == 'text'
    knowledge.Knowledges.has_file.assert_awaited_once_with('kb', 'doc', db=db)
    knowledge.Knowledges.has_file.return_value = False
    with pytest.raises(models.HTTPException) as error:
        await models._verify_knowledge_file_access([item], user, db)
    assert error.value.status_code == 400


async def test_save_rejects_nonexistent_file_even_for_admin(monkeypatch):
    monkeypatch.setattr(models.Files, 'get_file_metadatas_by_ids', AsyncMock(return_value=[]))
    with pytest.raises(models.HTTPException) as error:
        await models._verify_knowledge_file_access([{'type': 'file', 'id': 'gone'}], ADMIN, AsyncMock())
    assert error.value.status_code == 400


async def test_inaccessible_file_rejected_before_reading_hints(monkeypatch):
    metadata = AsyncMock()
    monkeypatch.setattr(models.Files, 'get_file_metadatas_by_ids', metadata)
    monkeypatch.setattr(models, 'has_access_to_file', AsyncMock(return_value=False))
    with pytest.raises(models.HTTPException) as error:
        await models._verify_knowledge_file_access([{'type': 'file', 'id': 'private'}], USER, AsyncMock())
    assert error.value.status_code == 403
    metadata.assert_not_awaited()
