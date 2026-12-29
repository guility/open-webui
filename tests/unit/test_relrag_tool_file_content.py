"""Tests for reading managed knowledge files through the built-in tools."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2] / 'backend'
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

if not os.environ.get('WEBUI_SECRET_KEY'):
    os.environ['WEBUI_SECRET_KEY'] = 'relrag-tool-file-tests-only'

from open_webui.models.users import UserModel  # noqa: E402
from open_webui.retrieval import relrag_obo, utils as retrieval_utils  # noqa: E402
from open_webui.tools import builtin  # noqa: E402

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_managed_knowledge_tool_uses_relrag_indexed_text_before_local_loader(monkeypatch):
    import open_webui.config as config

    user = UserModel(
        id='user-1',
        email='user@example.test',
        name='Test User',
        role='user',
        last_active_at=0,
        updated_at=0,
        created_at=0,
    )
    file = SimpleNamespace(
        id='file-123',
        filename='report.pdf',
        path='s3://managed-bucket/blobs/content-addressed-key',
        data={},
        meta={'content_type': 'application/pdf'},
    )
    monkeypatch.setattr(config, 'RELRAG_MANAGED_STORAGE', True)
    monkeypatch.setattr(config, 'S3_BUCKET_NAME', 'managed-bucket')
    get_indexed_text = AsyncMock(return_value='Text extracted from the source PDF.')
    monkeypatch.setattr(relrag_obo, 'get_relrag_indexed_text', get_indexed_text)
    loader = Mock(side_effect=AssertionError('Slim loader must not parse managed PDFs'))
    monkeypatch.setattr(retrieval_utils, 'build_loader_from_config', loader)

    content = await builtin._get_knowledge_tool_file_content(file, user.model_dump())

    assert content == 'Text extracted from the source PDF.'
    assert file.data == {'content': content}
    get_indexed_text.assert_awaited_once_with('file-123', user)
    loader.assert_not_called()
