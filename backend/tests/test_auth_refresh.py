"""Refreshing must keep an active session alive."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth.authentication as authentication  # noqa: E402
import auth.storage as storage  # noqa: E402


@pytest.fixture()
def authdb(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "auth.db")
    monkeypatch.setattr(
        authentication,
        "create_access_token",
        lambda subject, desktop=False: "access-token",
    )
    return storage


def test_refresh_slides_expiry_forward(authdb):
    soon = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    storage.save_refresh_token("tok-1", "zohair", soon)

    access, username, desktop = authentication.refresh_access_token("tok-1")

    assert access == "access-token"
    assert username == "zohair"
    assert desktop is False

    conn = storage.get_connection()
    try:
        row = conn.execute(
            "SELECT expires_at FROM refresh_tokens WHERE token_hash = ?",
            (storage._hash_token("tok-1"),),
        ).fetchone()
    finally:
        conn.close()

    expires = datetime.fromisoformat(row["expires_at"])
    assert expires > datetime.now(timezone.utc) + timedelta(days=25)


def test_expired_refresh_token_is_rejected(authdb):
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    storage.save_refresh_token("old", "zohair", past)

    assert authentication.refresh_access_token("old") == (None, None, False)


def test_refresh_window_is_at_least_thirty_days():
    assert authentication.REFRESH_TOKEN_EXPIRE_DAYS >= 30
