"""RelRAG owns deletion, the grace period and GC. Keep recovery metadata off all live file paths."""

import asyncio
import logging
import time

from open_webui.internal.db import Base, get_async_db
from sqlalchemy import JSON, BigInteger, Column, Text, delete

log = logging.getLogger(__name__)


class RetainedFile(Base):
    __tablename__ = 'relrag_file_trash'

    file_id = Column(Text, primary_key=True)
    knowledge_id = Column(Text, nullable=False)
    expires_at = Column(BigInteger, nullable=False, index=True)
    snapshot = Column(JSON, nullable=False)


async def clean_expired_metadata():
    while True:
        try:
            async with get_async_db() as db:
                await db.execute(delete(RetainedFile).where(RetainedFile.expires_at <= int(time.time())))
                await db.commit()
        except Exception:
            log.exception('Unable to remove expired RelRAG recovery metadata')
        await asyncio.sleep(60)
