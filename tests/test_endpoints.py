"""Tests for the single-resource endpoints and the fields read from them."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from monta import (
    Application,
    ChargePoint,
    KwhConsumption,
    KwhConsumptionPeriod,
    MontaApiClientError,
    TokenResponse,
    Wallet,
)

from .conftest import FakeResponse, token_payload

CHARGE = {
    "id": 5,
    "chargePointId": 7,
    "state": "completed",
    "humanReadableId": "ABC",
    "consumedKwh": 12.5,
}

TRANSACTION = {
    "id": 9,
    "state": "complete",
    "summary": "Charge",
    "fromAmount": 10.0,
    "toAmount": 10.0,
    "exchangeRate": 1.0,
}


def client_answering(build_client, path: str, payload: dict):
    """Return a client whose request to path is answered with payload."""
    return build_client(
        {
            "auth/token": [FakeResponse(200, token_payload("1"))],
            path: [FakeResponse(200, payload)],
        }
    )


def last_path(session) -> str:
    """Return the path of the last request the client made."""
    return session.paths()[-1]


async def test_get_charge(build_client) -> None:
    """A single charge is fetched by id."""
    client, session = client_answering(build_client, "charges/5", CHARGE)

    charge = await client.async_get_charge(5)

    assert last_path(session) == "charges/5"
    assert (charge.id, charge.charge_point_id, charge.state) == (5, 7, "completed")
    assert charge.consumed_kwh == 12.5


async def test_get_wallet_transaction(build_client) -> None:
    """A single wallet transaction is fetched by id."""
    client, session = client_answering(
        build_client, "wallet-transactions/9", TRANSACTION
    )

    transaction = await client.async_get_wallet_transaction(9)

    assert last_path(session) == "wallet-transactions/9"
    assert (transaction.id, transaction.state) == (9, "complete")


@pytest.mark.parametrize(
    ("period", "expected"),
    [
        (None, 3600),
        (KwhConsumptionPeriod.FIFTEEN_MINUTES, 900),
        (300, 300),
    ],
)
async def test_get_charge_kwh_consumption(build_client, period, expected) -> None:
    """The breakdown is asked for in the requested interval and parsed."""
    client, session = client_answering(
        build_client,
        "charges/5/kwh-consumption",
        {
            "chargeId": 5,
            "consumptionPeriodSizeInSeconds": expected,
            "kwhConsumption": [
                {"time": "2026-12-01T15:00:00Z", "value": 1.5},
                {"time": "2026-12-01T16:00:00Z", "value": None},
            ],
        },
    )

    if period is None:
        result = await client.async_get_charge_kwh_consumption(5)
    else:
        result = await client.async_get_charge_kwh_consumption(5, period)

    assert last_path(session) == (
        f"charges/5/kwh-consumption?consumptionPeriodSizeInSeconds={expected}"
    )
    assert result.charge_id == 5
    assert result.consumption_period_size_in_seconds == expected
    assert result.kwh_consumption == [
        KwhConsumption(datetime(2026, 12, 1, 15, tzinfo=UTC), 1.5),
        KwhConsumption(datetime(2026, 12, 1, 16, tzinfo=UTC), None),
    ]


async def test_kwh_consumption_refuses_an_interval_the_api_does_not_offer(
    build_client,
) -> None:
    """An unsupported interval fails before any request is made."""
    client, session = client_answering(build_client, "charges/5", {})

    with pytest.raises(ValueError):
        await client.async_get_charge_kwh_consumption(5, 120)

    assert session.paths() == []


async def test_kwh_consumption_without_a_breakdown_is_empty(build_client) -> None:
    """A charge without a breakdown parses to no intervals."""
    client, _ = client_answering(
        build_client,
        "charges/5/kwh-consumption",
        {"chargeId": 5, "consumptionPeriodSizeInSeconds": 3600, "kwhConsumption": None},
    )

    result = await client.async_get_charge_kwh_consumption(5)

    assert result.kwh_consumption == []


async def test_get_auth_information_keeps_scopes_but_not_the_secret(
    build_client,
) -> None:
    """The application's scopes are kept; its client secret is dropped."""
    client, session = client_answering(
        build_client,
        "auth/me",
        {
            "id": 3,
            "userId": 42,
            "name": "Home Assistant",
            "clientId": "client-id",
            "clientSecret": "s3cret",
            "scopes": ["charge-points", "charge-transactions"],
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
        },
    )

    application = await client.async_get_auth_information()

    assert last_path(session) == "auth/me"
    assert application == Application(
        id=3,
        name="Home Assistant",
        client_id="client-id",
        scopes=["charge-points", "charge-transactions"],
        user_id=42,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert "s3cret" not in repr(application)


def test_wallet_reads_its_owner() -> None:
    """The wallet keeps the id of whoever owns it."""
    wallet = Wallet.from_dict({"id": 1, "ownerType": "team", "ownerId": 77})

    assert wallet.owner_id == 77


def test_token_response_reads_the_application_and_keeps_the_user_id() -> None:
    """applicationId is read; userId is passed through untouched."""
    token = TokenResponse.from_dict({**token_payload("1"), "applicationId": 3})

    assert token.application_id == 3
    assert token.user_id == "user-1"


@pytest.mark.parametrize("key", ["accessTokenExpirationDate", "refreshTokenExpirationDate"])
@pytest.mark.parametrize("value", [None, "not a date"])
def test_token_response_without_a_readable_expiry_is_an_api_error(key, value) -> None:
    """A token that cannot say when it expires cannot be refreshed on time."""
    with pytest.raises(MontaApiClientError, match=key):
        TokenResponse.from_dict({**token_payload("1"), key: value})


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"maxKw": 11.0}, 11.0),
        ({"maxKW": 22.0}, 22.0),
        ({"maxKw": 11.0, "maxKW": 22.0}, 11.0),
        ({"maxKw": None, "maxKW": 22.0}, 22.0),
        ({}, None),
    ],
)
def test_charge_point_reads_either_spelling_of_max_kw(payload, expected) -> None:
    """The API documents maxKw and maxKW; maxKw wins when both are set."""
    charge_point = ChargePoint.from_dict(
        {"id": 1, "createdAt": None, "updatedAt": None, **payload}
    )

    assert charge_point.max_kw == expected
