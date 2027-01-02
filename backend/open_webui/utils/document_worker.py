"""Render a cited document in a bounded subprocess without service credentials."""

import asyncio
import os
import sys
from pathlib import Path

from fastapi import HTTPException

_render_slots = asyncio.Semaphore(2)


async def render_document(payload: bytes) -> bytes:
    async with _render_slots:
        return await _render(payload)


async def _render(archive: bytes) -> bytes:
    inherited = ('PATH', 'HOME', 'LANG', 'PYTHONPATH', 'LD_LIBRARY_PATH')
    env = {key: os.environ[key] for key in inherited if key in os.environ}
    # openpyxl imports NumPy. Keep OpenBLAS within the worker's address space even on large hosts.
    env['OPENBLAS_NUM_THREADS'] = '1'
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        '-P',  # Don't shadow stdlib modules with open_webui/utils/calendar.py etc.
        str(Path(__file__).with_name('document_render.py')),
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        content, _ = await asyncio.wait_for(process.communicate(archive), timeout=35)
    except TimeoutError as exc:
        raise HTTPException(413, 'Document took too long to render') from exc
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode == 2:
        raise HTTPException(413, 'Document is too large')
    if process.returncode == 3:
        raise ValueError(content[:240].decode('utf-8', 'replace'))
    if process.returncode or not content:
        raise HTTPException(422, 'Could not render document')
    return content
