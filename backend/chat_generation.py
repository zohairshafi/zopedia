"""In-process registry of chat generations that are still running.

The streaming handler starts generation in a background task so it survives a
client disconnect. This registry lets a reconnecting client ask whether a
generation for a thread is still in flight and poll until the answer lands.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

_LOCK = threading.Lock()
_ACTIVE: dict[tuple[str, str], dict] = {}


def register(
    username: str,
    thread_id: str,
    assistant_message_id: str,
    parent_id: Optional[str] = None,
) -> None:
    with _LOCK:
        _ACTIVE[(username, thread_id)] = {
            "assistant_message_id": assistant_message_id,
            "parent_id": parent_id,
            "started_at": time.time(),
        }


def unregister(
    username: str,
    thread_id: str,
    assistant_message_id: Optional[str] = None,
) -> None:
    """Remove a generation. A mismatched assistant id is ignored."""
    with _LOCK:
        key = (username, thread_id)
        entry = _ACTIVE.get(key)
        if entry is None:
            return
        if (
            assistant_message_id
            and entry.get("assistant_message_id") != assistant_message_id
        ):
            return
        _ACTIVE.pop(key, None)


def pending_for(username: str, thread_id: str) -> Optional[dict]:
    with _LOCK:
        entry = _ACTIVE.get((username, thread_id))
        return dict(entry) if entry else None
