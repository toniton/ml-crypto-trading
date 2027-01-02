from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, model_validator


class SecurityType(str, Enum):
    """Supported Interactive Brokers security types for Phase 1 TradFi trading."""

    STK = "STK"
    CASH = "CASH"


class OrderTimeInForce(str, Enum):
    """Supported order time-in-force directives for TradFi venues."""

    DAY = "DAY"
    GTC = "GTC"


class InstrumentConfig(BaseModel):
    """Optional TradFi contract and execution routing metadata for an asset."""

    sec_type: SecurityType = Field(
        default=SecurityType.STK,
        description="Security type: STK (equities/ETFs) or CASH (spot forex).",
    )
    routing_exchange: str = Field(
        default="SMART",
        min_length=1,
        description="Order routing exchange (e.g. SMART for equities, IDEALPRO for FX).",
    )
    primary_exchange: Optional[str] = Field(
        default=None,
        description="Optional listing exchange to disambiguate contracts (e.g. NASDAQ).",
    )
    allow_extended_hours: bool = Field(
        default=False,
        description="Allow order execution and historical bars outside RTH.",
    )
    order_tif: OrderTimeInForce = Field(
        default=OrderTimeInForce.DAY,
        description="Time-in-force directive: DAY or GTC.",
    )
    allow_fractional: bool = Field(
        default=False,
        description="Enable fractional share sizing (requires DAY time-in-force).",
    )

    @model_validator(mode="after")
    def _validate_fractional_tif(self) -> InstrumentConfig:
        if self.allow_fractional and self.order_tif == OrderTimeInForce.GTC:
            raise ValueError(
                "Interactive Brokers does not support GTC time-in-force with "
                "fractional share quantities; use DAY."
            )
        return self
