"""Monta API Client for Python.

A Python client library for the Monta EV charging API.
"""

from .client import InMemoryTokenStorage, MontaApiClient, TokenStorage
from .const import ChargerStatus, WalletStatus
from .exceptions import (
    MontaApiClientAuthenticationError,
    MontaApiClientCommunicationError,
    MontaApiClientError,
    MontaApiClientRateLimitError,
)
from .models import (
    Address,
    Application,
    Balance,
    Charge,
    ChargeKwhConsumption,
    ChargePoint,
    ChargeState,
    Connector,
    Coordinates,
    Currency,
    KwhConsumption,
    KwhConsumptionPeriod,
    Location,
    SOC,
    SOCSource,
    TokenResponse,
    Wallet,
    WalletTransaction,
    WalletTransactionState,
)

__version__ = "1.1.0"

__all__ = [
    # Client
    "MontaApiClient",
    "TokenStorage",
    "InMemoryTokenStorage",
    # Exceptions
    "MontaApiClientError",
    "MontaApiClientCommunicationError",
    "MontaApiClientAuthenticationError",
    "MontaApiClientRateLimitError",
    # Models
    "TokenResponse",
    "ChargePoint",
    "Charge",
    "Wallet",
    "Balance",
    "Currency",
    "WalletTransaction",
    "SOC",
    "Coordinates",
    "Address",
    "Location",
    "Connector",
    "ChargeKwhConsumption",
    "KwhConsumption",
    "Application",
    # Enums
    "KwhConsumptionPeriod",
    "ChargeState",
    "ChargerStatus",
    "WalletStatus",
    "WalletTransactionState",
    "SOCSource",
]
