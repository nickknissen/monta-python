"""Tests for the query string async_get_charges sends."""

from __future__ import annotations

import pytest

from .conftest import FakeResponse, token_payload


def charges_path(session) -> str:
    """Return the path of the charges request the client made."""
    return next(p for p in session.paths() if p.startswith("charges"))


@pytest.mark.parametrize(
    ("active", "expected"),
    [
        (True, "charges?page=0&perPage=10&active=true"),
        (False, "charges?page=0&perPage=10"),
        (None, "charges?page=0&perPage=10"),
    ],
)
async def test_active_is_sent_only_when_true(build_client, active, expected) -> None:
    """active=True asks the API for current charges, anything else sends nothing."""
    client, session = build_client(
        {
            "auth/token": [FakeResponse(200, token_payload("1"))],
            "charges": [FakeResponse(200, {"data": []})],
        }
    )

    await client.async_get_charges(active=active)

    assert charges_path(session) == expected
