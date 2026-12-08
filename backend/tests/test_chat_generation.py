"""Chat generation status survives a client disconnect."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import chat_generation as generations  # noqa: E402


def test_register_pending_and_unregister():
    generations.register("zohair", "thread-1", "assistant-1", "user-1")

    pending = generations.pending_for("zohair", "thread-1")
    assert pending is not None
    assert pending["assistant_message_id"] == "assistant-1"
    assert pending["parent_id"] == "user-1"
    assert generations.pending_for("someone-else", "thread-1") is None

    generations.unregister("zohair", "thread-1", "assistant-1")
    assert generations.pending_for("zohair", "thread-1") is None


def test_unregister_ignores_a_different_generation():
    generations.register("zohair", "thread-2", "assistant-2")

    generations.unregister("zohair", "thread-2", "assistant-stale")
    assert generations.pending_for("zohair", "thread-2") is not None

    generations.unregister("zohair", "thread-2", "assistant-2")
    assert generations.pending_for("zohair", "thread-2") is None
