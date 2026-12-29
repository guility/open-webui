"""Port these hooks when updating Open WebUI. Searches never repair KB membership."""

from typing import Literal

import httpx
from fastapi import HTTPException
from open_webui.models.knowledge import Knowledges
from open_webui.retrieval import relrag_obo


async def change(knowledge_id: str, user, operation: Literal['add', 'remove'], file_ids: list[str]) -> None:
    """Only touch the affected links. Concurrent uploads in the same KB must survive."""
    if not file_ids:
        return
    try:
        await relrag_obo.sync_relrag_knowledge_memberships(knowledge_id, file_ids, user, operation=operation)
    except relrag_obo.MissingRelRAGIdentity as exc:
        raise HTTPException(403, 'RelRAG requires a linked user identity.') from exc
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response.is_error else 502
        if code == 409:
            raise HTTPException(409, 'Wait for RelRAG file registration to finish and try again.') from exc
        raise HTTPException(code, 'RelRAG rejected the knowledge membership change.') from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(504, 'RelRAG did not confirm the knowledge membership change.') from exc
    except ValueError as exc:
        raise HTTPException(502, 'Invalid RelRAG knowledge membership acknowledgement.') from exc
    except (RuntimeError, httpx.HTTPError) as exc:
        raise HTTPException(503, 'Unable to synchronize knowledge membership with RelRAG.') from exc


async def detach_all(knowledge_id: str, user, db) -> None:
    """Explicit reset/delete only. A failed read can never turn into an empty replacement."""
    names = await Knowledges.get_membership_file_names(knowledge_id, db=db)
    await change(knowledge_id, user, 'remove', list(names))
