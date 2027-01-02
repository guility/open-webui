"""Keep imports and migrations isolated from the developer's Open WebUI instance."""

import os
import secrets
import tempfile
from pathlib import Path

_data = tempfile.TemporaryDirectory(prefix='relrag-test-')
os.environ.update(
    DATA_DIR=_data.name,
    DATABASE_URL=f'sqlite:///{Path(_data.name) / "test.db"}',
    WEBUI_SECRET_KEY=secrets.token_hex(32),
    OFFLINE_MODE='true',
    ENABLE_VERSION_UPDATE_CHECK='false',
    STORAGE_PROVIDER='local',
)
