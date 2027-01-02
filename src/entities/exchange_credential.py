from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class ExchangeCredential(BaseModel):
    """Domain entity representing persisted exchange API credentials."""

    id: Optional[int] = None
    provider: str
    api_key: Optional[str] = None
    secret_key: Optional[str] = None
    extra_config: dict[str, Any] = Field(default_factory=dict)
    created_timestamp: Optional[datetime] = None
    last_updated_timestamp: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


@dataclass(frozen=True)
class ProviderSpec:
    """Static metadata describing an exchange provider's authentication schema."""

    provider: str
    display_name: str
    auth_type: Literal["hmac", "ed25519", "gateway"]
    market_type: Literal["crypto", "tradfi"] = "crypto"
    supports_region: bool = False
    supports_trading_mode: bool = False
    supports_data_feed: bool = False
    supports_fee_overrides: bool = False
    default_maker_fee_pct: Optional[str] = None
    default_taker_fee_pct: Optional[str] = None


@dataclass(frozen=True)
class ResolvedExchangeCredentials:
    """Decrypted runtime credentials resolved from DB or environment fallback."""

    provider: str
    api_key: Optional[str] = None
    secret_key: Optional[str] = None
    extra_config: dict[str, Any] = field(default_factory=dict)
    source: Literal["database", "env", "none"] = "none"
