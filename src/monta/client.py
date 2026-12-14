"""API client for Monta."""

from __future__ import annotations

import asyncio
import logging
import socket
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from .const import (
    API_BASE_URL,
    DEFAULT_TIMEOUT,
    HTTP_FORBIDDEN,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    PREEMPTIVE_REFRESH_TTL_IN_SECONDS,
    PRIVATE_INFORMATION,
)
from .exceptions import (
    MontaApiClientAuthenticationError,
    MontaApiClientCommunicationError,
    MontaApiClientError,
    MontaApiClientRateLimitError,
)
from .models import (
    Application,
    Charge,
    ChargeKwhConsumption,
    ChargePoint,
    ChargeState,
    KwhConsumptionPeriod,
    TokenResponse,
    Wallet,
    WalletTransaction,
    WalletTransactionState,
)

_LOGGER = logging.getLogger(__name__)


class TokenStorage(ABC):
    """Abstract base class for token storage."""

    @abstractmethod
    async def load(self) -> dict[str, Any] | None:
        """Load stored token data."""

    @abstractmethod
    async def save(self, data: dict[str, Any]) -> None:
        """Save token data."""


class InMemoryTokenStorage(TokenStorage):
    """Simple in-memory token storage implementation."""

    def __init__(self):
        """Initialize in-memory storage."""
        self._data: dict[str, Any] | None = None

    async def load(self) -> dict[str, Any] | None:
        """Load stored token data."""
        return self._data

    async def save(self, data: dict[str, Any]) -> None:
        """Save token data."""
        self._data = data


class MontaApiClient:
    """Represents a Monta API client.

    This class provides methods to interact with the Monta public API,
    such as obtaining an access token, retrieving available charges, and
    managing charging sessions.

    Usage example:
    ```python
    import aiohttp
    from monta import MontaApiClient

    async with aiohttp.ClientSession() as session:
        client = MontaApiClient(
            client_id="your_client_id",
            client_secret="your_client_secret",
            session=session,
        )
        chargers = await client.async_get_charge_points()
    ```
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        session: aiohttp.ClientSession,
        token_storage: TokenStorage | None = None,
    ) -> None:
        """Initialize the MontaApiClient.

        Args:
            client_id: Your Monta API client ID
            client_secret: Your Monta API client secret
            session: An aiohttp ClientSession for making requests
            token_storage: Optional custom token storage implementation.
                          If not provided, uses InMemoryTokenStorage.
        """
        self._client_id = client_id
        self._client_secret = client_secret
        self._session = session
        self._token_storage = token_storage or InMemoryTokenStorage()
        self._token_data: dict[str, Any] | None = None
        self._get_token_lock = asyncio.Lock()
        # Counts the token sets this client has stored. A request notes the
        # generation its token came from, so that when several are refused at
        # once they can tell "nobody has replaced these tokens yet" from
        # "somebody already did while I was waiting".
        self._token_generation = 0

    async def async_request_token(self) -> TokenResponse:
        """Obtain access token with clientId and secret."""
        response_json = await self._api_wrapper(
            path="auth/token",
            method="post",
            data={"clientId": self._client_id, "clientSecret": self._client_secret},
        )

        return TokenResponse.from_dict(response_json)

    async def async_authenticate(self) -> TokenResponse:
        """Obtain access token and store it."""
        token_response = await self.async_request_token()

        async with self._get_token_lock:
            await self._async_update_token_data(
                token_response.access_token,
                token_response.access_token_expiration_date,
                token_response.refresh_token,
                token_response.refresh_token_expiration_date,
            )

        return token_response

    async def async_get_auth_information(self) -> Application:
        """Get the application the client id belongs to.

        Its scopes say which endpoints the credentials may call, so a caller
        can tell a user which permission is missing before a request fails.

        Returns:
            An Application object. The client secret the API also returns is
            not kept.
        """
        response = await self._async_authorized_request(
            method="get",
            path="auth/me",
        )

        return Application.from_dict(response)

    async def async_get_charge_points(
        self, page: int = 0, per_page: int = 10
    ) -> dict[int, ChargePoint]:
        """Get available charge points for the user.

        Args:
            page: The page number to retrieve (0-indexed). Defaults to 0.
            per_page: The number of charge points per page. Defaults to 10.

        Returns:
            A dictionary mapping charge point IDs to ChargePoint objects.
        """
        response = await self._async_authorized_request(
            method="get",
            path=f"charge-points?page={page}&perPage={per_page}",
        )

        return {
            item["id"]: ChargePoint.from_dict(item)
            for item in response["data"]
            if item.get("serialNumber") is not None
        }

    async def async_get_all_charge_points(
        self, per_page: int = 100
    ) -> dict[int, ChargePoint]:
        """Get all charge points for the user, following pagination.

        Unlike :meth:`async_get_charge_points`, which returns a single page
        (10 items by default), this method walks every page reported by the
        response ``meta.totalPageCount`` so accounts with more charge points
        than one page holds are fully represented.

        Args:
            per_page: The number of charge points requested per page.
                Defaults to 100 (the API maximum); the API may cap it lower,
                in which case additional pages are fetched as needed.

        Returns:
            A dictionary mapping charge point IDs to ChargePoint objects
            across all pages.
        """
        charge_points: dict[int, ChargePoint] = {}
        page = 0
        while True:
            response = await self._async_authorized_request(
                method="get",
                path=f"charge-points?page={page}&perPage={per_page}",
            )

            data = response.get("data") or []
            charge_points.update(
                {
                    item["id"]: ChargePoint.from_dict(item)
                    for item in data
                    if item.get("serialNumber") is not None
                }
            )

            meta = response.get("meta") or {}
            total_page_count = meta.get("totalPageCount", 0)
            page += 1
            if page >= total_page_count or not data:
                break

        return charge_points

    async def async_get_charge_point(self, charge_point_id: int) -> ChargePoint:
        """Get a specific charge point by ID.

        Args:
            charge_point_id: The ID of the charge point to retrieve.

        Returns:
            A ChargePoint object with detailed information.
        """
        response = await self._async_authorized_request(
            method="get",
            path=f"charge-points/{charge_point_id}",
        )

        return ChargePoint.from_dict(response)

    async def async_get_charges(
        self,
        charge_point_id: int | None = None,
        state: ChargeState | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 0,
        per_page: int = 10,
        active: bool | None = None,
    ) -> list[Charge]:
        """Retrieve a list of charges.

        Args:
            charge_point_id: Optional ID of the charge point to filter by.
                           If not provided, retrieves charges for all charge points.
            state: Filter by charge state using ChargeState enum
            from_date: Filter charges from this date (datetime object)
            to_date: Filter charges until this date (datetime object)
            page: The page number to retrieve (0-indexed). Defaults to 0.
            per_page: The number of charges per page. Defaults to 10.
            active: When True, only charges still in progress plus charges
                    completed in the last 15 minutes, so a poll for the current
                    charge also sees it end. None or False applies no filter.

        Returns:
            A list of Charge objects, sorted by ID (most recent first).
        """
        # Build query parameters
        params = [f"page={page}", f"perPage={per_page}"]

        if charge_point_id is not None:
            params.insert(0, f"chargePointId={charge_point_id}")
        if state is not None:
            params.append(f"state={state.value}")
        if active:
            params.append("active=true")
        if from_date is not None:
            # Convert to UTC and format as ISO8601 with Z suffix
            utc_from = from_date.astimezone(timezone.utc)
            params.append(f"fromDate={utc_from.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        if to_date is not None:
            # Convert to UTC and format as ISO8601 with Z suffix
            utc_to = to_date.astimezone(timezone.utc)
            params.append(f"toDate={utc_to.strftime('%Y-%m-%dT%H:%M:%SZ')}")

        query_string = "&".join(params)

        response = await self._async_authorized_request(
            method="get",
            path=f"charges?{query_string}",
        )

        charges = response.get("data")

        if charges is None:
            _LOGGER.warning("No charges found in response!")
            charges = []

        charge_objects = [Charge.from_dict(charge) for charge in charges]
        return sorted(charge_objects, key=lambda charge: -charge.id)

    async def async_get_charge(self, charge_id: int) -> Charge:
        """Get a single charge by ID.

        Args:
            charge_id: The ID of the charge to retrieve.

        Returns:
            A Charge object.
        """
        response = await self._async_authorized_request(
            method="get",
            path=f"charges/{charge_id}",
        )

        return Charge.from_dict(response)

    async def async_get_charge_kwh_consumption(
        self,
        charge_id: int,
        period: KwhConsumptionPeriod = KwhConsumptionPeriod.ONE_HOUR,
    ) -> ChargeKwhConsumption:
        """Get a charge's kWh consumption broken down into intervals.

        Only available for charges on charge points connected to Monta over
        OCPP.

        Args:
            charge_id: The ID of the charge.
            period: Length of each interval. Defaults to one hour.

        Returns:
            A ChargeKwhConsumption object, one entry per interval.
        """
        period = KwhConsumptionPeriod(period)
        response = await self._async_authorized_request(
            method="get",
            path=(
                f"charges/{charge_id}/kwh-consumption"
                f"?consumptionPeriodSizeInSeconds={period.value}"
            ),
        )

        return ChargeKwhConsumption.from_dict(response)

    async def async_start_charge(self, charge_point_id: int) -> Charge:
        """Start a charge on the specified charge point.

        Args:
            charge_point_id: The ID of the charge point to start charging on

        Returns:
            A Charge object representing the started charging session.
        """
        _LOGGER.debug("Trying to start a charge on: %s", charge_point_id)

        response = await self._async_authorized_request(
            method="post",
            path="charges",
            data={"chargePointId": charge_point_id},
        )

        _LOGGER.debug("Started a charge on: %s", charge_point_id)

        return Charge.from_dict(response)

    async def async_stop_charge(self, charge_id: int) -> Charge:
        """Stop a charge.

        Args:
            charge_id: The ID of the charge to stop

        Returns:
            A Charge object representing the stopped charging session.
        """
        _LOGGER.debug("Trying to stop a charge with id: %s", charge_id)

        response = await self._async_authorized_request(
            method="post",
            path=f"charges/{charge_id}/stop",
        )

        _LOGGER.debug("Stopped charge for chargeId: %s", charge_id)

        return Charge.from_dict(response)

    async def async_get_wallet_transactions(
        self,
        state: WalletTransactionState | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 0,
        per_page: int = 10,
    ) -> list[WalletTransaction]:
        """Retrieve wallet transactions with optional filtering and pagination.

        Args:
            state: Filter by transaction state using WalletTransactionState enum
            from_date: Filter transactions from this date (datetime object)
            to_date: Filter transactions until this date (datetime object)
            page: The page number to retrieve (0-indexed). Defaults to 0.
            per_page: The number of transactions per page. Defaults to 10.

        Returns:
            A list of WalletTransaction objects, sorted by ID (most recent first).
        """
        # Build query parameters
        params = [f"page={page}", f"perPage={per_page}"]

        if state is not None:
            params.append(f"state={state.value}")
        if from_date is not None:
            # Convert to UTC and format as ISO8601 with Z suffix
            utc_from = from_date.astimezone(timezone.utc)
            params.append(f"fromDate={utc_from.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        if to_date is not None:
            # Convert to UTC and format as ISO8601 with Z suffix
            utc_to = to_date.astimezone(timezone.utc)
            params.append(f"toDate={utc_to.strftime('%Y-%m-%dT%H:%M:%SZ')}")

        query_string = "&".join(params)

        response = await self._async_authorized_request(
            method="get",
            path=f"wallet-transactions?{query_string}",
        )

        transactions = response.get("data")

        if transactions is None:
            _LOGGER.warning("No transactions found in response!")
            transactions = []

        transaction_objects = [WalletTransaction.from_dict(tx) for tx in transactions]
        return sorted(transaction_objects, key=lambda transaction: -transaction.id)

    async def async_get_wallet_transaction(
        self, transaction_id: int
    ) -> WalletTransaction:
        """Get a single wallet transaction by ID.

        Args:
            transaction_id: The ID of the transaction to retrieve.

        Returns:
            A WalletTransaction object.
        """
        response = await self._async_authorized_request(
            method="get",
            path=f"wallet-transactions/{transaction_id}",
        )

        return WalletTransaction.from_dict(response)

    async def async_get_personal_wallet(self) -> Wallet:
        """Retrieve personal wallet information.

        Returns:
            A Wallet object containing balance and currency information.
        """
        response = await self._async_authorized_request(
            method="get",
            path="wallets/personal",
        )

        return Wallet.from_dict(response)

    async def async_get_access_token(self) -> str:
        """Get a valid access token, refreshing if necessary.

        Returns:
            A valid access token.

        Raises:
            MontaApiClientAuthenticationError: If authentication fails.
        """
        async with self._get_token_lock:
            token_data = await self._ensure_token_data_loaded()

            if self._is_access_token_valid(token_data):
                _LOGGER.debug("Access Token still valid, using it")
                return token_data["access_token"]

            if self._is_refresh_token_valid(token_data):
                _LOGGER.debug("Refresh Token still valid, using it")
                params = {"refreshToken": token_data["refresh_token"]}

                try:
                    response_json = await self._api_wrapper(
                        path="auth/refresh",
                        method="post",
                        data=params,
                    )
                except MontaApiClientAuthenticationError as err:
                    if err.status != HTTP_UNAUTHORIZED:
                        raise
                    # Refresh tokens rotate, and the stored one can be out of
                    # date or revoked while the client id and secret remain
                    # perfectly good. Falling back to them keeps the caller
                    # from having to ask the user for credentials that were
                    # never the problem.
                    _LOGGER.debug(
                        "Refresh token was refused, falling back to the "
                        "client credentials"
                    )
                else:
                    token_response = TokenResponse.from_dict(response_json)

                    await self._async_update_token_data(
                        token_response.access_token,
                        token_response.access_token_expiration_date,
                        token_response.refresh_token,
                        token_response.refresh_token_expiration_date,
                    )

                    return token_response.access_token

            _LOGGER.debug("No token is valid, requesting new tokens")
            # Call async_request_token directly to avoid deadlock
            # (we already hold self._get_token_lock here)
            response = await self.async_request_token()

            await self._async_update_token_data(
                response.access_token,
                response.access_token_expiration_date,
                response.refresh_token,
                response.refresh_token_expiration_date,
            )

            return response.access_token

    async def _async_authorized_request(
        self,
        method: str,
        path: str,
        data: dict | None = None,
    ) -> Any:
        """Make a bearer token request, replacing a token the API refuses.

        Whether an access token is still good is judged here, against the
        expiry the API reported and this machine's clock, so the API can
        refuse one this client still believes in: the clocks can disagree, or
        the token can be revoked ahead of its expiry. Surfacing that as an
        authentication error would be misleading, since the credentials are
        fine, so the token is replaced and the request tried once more.

        Only a refused token is retried, which is safe for the requests that
        start and stop a charge: the API turned those down before acting on
        them, so the retry is the first one to take effect.

        Args:
            method: HTTP method (get, post, etc.)
            path: API endpoint path
            data: Optional request body data

        Returns:
            The JSON response from the API.

        Raises:
            MontaApiClientAuthenticationError: If the replacement token is
                refused as well, or if the credentials no longer work.
        """
        access_token = await self.async_get_access_token()
        # Read after the token is in hand, so this records the generation the
        # token being sent belongs to. Reading it earlier would miss the case
        # where the call above did the minting.
        generation = self._token_generation

        try:
            return await self._api_wrapper(
                method=method,
                path=path,
                headers={"authorization": f"Bearer {access_token}"},
                data=data,
            )
        except MontaApiClientAuthenticationError as err:
            if err.status != HTTP_UNAUTHORIZED:
                # A 403 turns down the request, not the token it was carrying,
                # so another token would be turned down in the same way.
                raise
            _LOGGER.debug("[%s] Access token was refused, replacing it", path)

        access_token = await self._async_replace_access_token(generation)

        return await self._api_wrapper(
            method=method,
            path=path,
            headers={"authorization": f"Bearer {access_token}"},
            data=data,
        )

    async def _async_replace_access_token(self, generation: int) -> str:
        """Return an access token minted after the given generation.

        Args:
            generation: The value of the token generation counter read before
                the request that was refused.

        Returns:
            A valid access token.
        """
        async with self._get_token_lock:
            token_data = await self._ensure_token_data_loaded()

            if generation != self._token_generation:
                # Another request already replaced the tokens this one was
                # refused with, so there is nothing left to do.
                _LOGGER.debug("Tokens were already replaced, reusing them")
                return token_data["access_token"]

            await self._async_discard_access_token()

        return await self.async_get_access_token()

    def _filter_private_information(self, data: Any) -> Any:
        """Filter private information from data for logging."""
        if isinstance(data, dict):
            filtered_data = {}
            for key, value in data.items():
                if isinstance(value, dict | list):
                    filtered_data[key] = self._filter_private_information(value)
                else:
                    filtered_data[key] = (
                        "*" * len(str(value)) if key in PRIVATE_INFORMATION else value
                    )
            return filtered_data
        elif isinstance(data, list):
            return [self._filter_private_information(item) for item in data]
        else:
            return data

    async def _api_wrapper(
        self,
        method: str,
        path: str,
        data: dict | None = None,
        headers: dict | None = None,
    ) -> Any:
        """Make an API request.

        Args:
            method: HTTP method (get, post, etc.)
            path: API endpoint path
            data: Optional request body data
            headers: Optional request headers

        Returns:
            The JSON response from the API.

        Raises:
            MontaApiClientAuthenticationError: For 401/403 errors
            MontaApiClientCommunicationError: For network/timeout errors
            MontaApiClientError: For other errors
        """
        default_headers = {
            "Content-type": "application/json; charset=UTF-8",
            "accept": "application/json",
        }

        all_headers = {**default_headers, **(headers or {})}

        try:
            async with asyncio.timeout(DEFAULT_TIMEOUT):
                response = await self._session.request(
                    method=method,
                    url=f"{API_BASE_URL}{path}",
                    headers=all_headers,
                    json=data,
                )

                _LOGGER.debug("[%s] Response header: %s", path, response.headers)
                _LOGGER.debug("[%s] Response status: %s", path, response.status)

                if response.status == HTTP_UNAUTHORIZED:
                    raise MontaApiClientAuthenticationError(
                        "Invalid credentials",
                        status=response.status,
                    )
                if response.status == HTTP_FORBIDDEN:
                    raise MontaApiClientAuthenticationError(
                        "Request not permitted",
                        status=response.status,
                    )
                if response.status == HTTP_TOO_MANY_REQUESTS:
                    raise MontaApiClientRateLimitError(
                        "Rate limit exceeded",
                        retry_after=self._parse_retry_after(
                            response.headers.get("Retry-After")
                        ),
                    )
                response.raise_for_status()
                response_json = await response.json()

                _LOGGER.debug(
                    "[%s] Response body: %s",
                    path,
                    self._filter_private_information(response_json),
                )

                return response_json

        except asyncio.TimeoutError as exception:
            raise MontaApiClientCommunicationError(
                "Timeout error fetching information",
            ) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            raise MontaApiClientCommunicationError(
                "Error fetching information",
            ) from exception
        except (MontaApiClientAuthenticationError, MontaApiClientRateLimitError):
            raise
        except Exception as exception:
            raise MontaApiClientError("Something really wrong happened!") from exception

    @staticmethod
    def _parse_retry_after(value: str | None) -> int | None:
        """Parse a ``Retry-After`` header value into seconds.

        Monta sends a delta-seconds value; only that form is supported here.
        Returns ``None`` when the header is absent or not a plain integer
        (e.g. an HTTP-date), leaving the backoff decision to the caller.
        """
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    async def _async_update_token_data(
        self,
        access_token: str | None,
        access_token_expiration: datetime | None,
        refresh_token: str | None,
        refresh_token_expiration: datetime | None,
    ) -> None:
        """Update token data in storage."""
        token_data = await self._ensure_token_data_loaded()

        if access_token is not None:
            token_data["access_token"] = access_token
        if access_token_expiration is not None:
            token_data["access_token_expiration"] = access_token_expiration.isoformat()
        if refresh_token is not None:
            token_data["refresh_token"] = refresh_token
        if refresh_token_expiration is not None:
            token_data["refresh_token_expiration"] = refresh_token_expiration.isoformat()

        self._token_generation += 1

        await self._token_storage.save(token_data)

    async def _async_discard_access_token(self) -> None:
        """Drop the refused access token so it is not handed out again.

        The refresh token is left alone: it is a separate credential and the
        API has said nothing about it. The generation counter is left alone
        too, since nothing has been stored in the refused token's place yet
        and a request still waiting has to see that for itself.
        """
        token_data = await self._ensure_token_data_loaded()

        token_data["access_token"] = None
        token_data["access_token_expiration"] = None

        await self._token_storage.save(token_data)

    async def _async_load_token_data(self) -> None:
        """Load token data from storage."""
        stored_data = await self._token_storage.load()
        if stored_data is None:
            self._token_data = self._create_empty_token_data()
        else:
            self._token_data = stored_data

    async def _ensure_token_data_loaded(self) -> dict[str, Any]:
        """Ensure token data is loaded before use."""
        if self._token_data is None:
            await self._async_load_token_data()

        if self._token_data is None:
            self._token_data = self._create_empty_token_data()

        return self._token_data

    @staticmethod
    def _create_empty_token_data() -> dict[str, Any]:
        """Return a default token data structure."""
        return {
            "access_token": None,
            "refresh_token": None,
            "access_token_expiration": None,
            "refresh_token_expiration": None,
        }

    def _is_access_token_valid(self, token_data: dict[str, Any] | None) -> bool:
        """Check if the access token is still valid."""
        if not token_data or not token_data.get("access_token"):
            return False

        expiration = token_data.get("access_token_expiration")
        if expiration is None:
            return False

        if isinstance(expiration, str):
            expiration = datetime.fromisoformat(expiration)

        preemptive_expire_time = expiration - timedelta(
            seconds=PREEMPTIVE_REFRESH_TTL_IN_SECONDS
        )

        return datetime.now(timezone.utc) < preemptive_expire_time

    def _is_refresh_token_valid(self, token_data: dict[str, Any] | None) -> bool:
        """Check if the refresh token is still valid."""
        if not token_data or not token_data.get("refresh_token"):
            return False

        expiration = token_data.get("refresh_token_expiration")
        if expiration is None:
            return False

        if isinstance(expiration, str):
            expiration = datetime.fromisoformat(expiration)

        preemptive_expire_time = expiration - timedelta(
            seconds=PREEMPTIVE_REFRESH_TTL_IN_SECONDS
        )

        return datetime.now(timezone.utc) < preemptive_expire_time
