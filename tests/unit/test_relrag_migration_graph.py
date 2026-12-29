"""The existing platform database and a clean upstream installation must both upgrade to head."""

import json
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

import open_webui

# mutmut copies the tests into a separate tree and imports the backend via PYTHONPATH.
WEBUI_DIR = Path(open_webui.__file__).resolve().parent


@pytest.mark.unit
def test_platform_and_upstream_share_one_upgrade_target(monkeypatch, tmp_path):
    # Loading older revisions imports open_webui.internal.db even during graph inspection.
    monkeypatch.setenv('WEBUI_SECRET_KEY', secrets.token_hex(32))
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('DATABASE_URL', f'sqlite:///{tmp_path / "graph.db"}')
    monkeypatch.setenv('ENABLE_DB_MIGRATIONS', 'false')
    scripts = ScriptDirectory(str(WEBUI_DIR / 'migrations'))
    head = scripts.get_current_head()
    platform = 'ca03b5647119'
    upstream = 'a8c3e5f2d917'
    for installed, missing in ((platform, upstream), (upstream, platform)):
        pending = {rev.revision for rev in scripts.iterate_revisions(head, installed, implicit_base=True)}
        assert missing in pending
        assert installed not in pending
        assert '0bd252b206fb' not in pending


@pytest.mark.integration
def test_platform_upgrade_preserves_chat_citations_and_reindex_state(tmp_path):
    """Run the real migration chain in a fresh process with only a temporary SQLite database."""
    db = tmp_path / 'test.db'
    url = f'sqlite:///{db}'
    env = {
        **os.environ,
        'DATABASE_URL': url,
        'DATABASE_MIGRATION_URL': url,
        'DATA_DIR': str(tmp_path),
        'WEBUI_SECRET_KEY': secrets.token_hex(32),
        'ENABLE_DB_MIGRATIONS': 'false',
        'OFFLINE_MODE': 'true',
    }

    def upgrade(target):
        subprocess.run(
            [sys.executable, '-m', 'alembic', 'upgrade', target],
            env=env,
            cwd=WEBUI_DIR,
            check=True,
            timeout=90,
        )

    upgrade('ca03b5647119')
    sources = [{'source': {'name': 'report.pdf'}, 'metadata': [{'page': 5, 'file_id': 'file-1'}]}]
    message = {'id': 'answer', 'role': 'assistant', 'content': 'See [1]', 'sources': sources}
    chat = {'history': {'messages': {'answer': message}, 'currentId': 'answer'}}
    with sqlite3.connect(db) as conn:
        conn.execute('INSERT INTO chat (id, user_id, chat) VALUES (?, ?, ?)', ('session', 'reader', json.dumps(chat)))
        conn.execute('UPDATE knowledge_reindex_job SET expires_at = 12345 WHERE slot = 1')
    upgrade('head')
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT expires_at FROM knowledge_reindex_job WHERE slot = 1').fetchone() == (12345,)
        assert conn.execute('SELECT current_message_id FROM chat').fetchone() == ('answer',)
        row = conn.execute('SELECT id, sources FROM chat_message').fetchone()
        assert row[0] == 'session-answer'
        assert json.loads(row[1]) == sources
