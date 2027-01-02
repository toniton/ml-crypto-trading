#!/usr/bin/env python3
from decimal import Decimal
from typing import Optional

from pydantic import RootModel
from pydantic.dataclasses import dataclass

from api.interfaces.trade_action import OrderStatus, TradeAction


# pylint: disable=too-many-instance-attributes
@dataclass
class Order:
    uuid: str
    provider_name: str
    ticker_symbol: str
    price: Decimal
    quantity: str
    trade_action: TradeAction
    created_time: float
    commit_hash: Optional[str] = None
    executed_time: Optional[float] = None
    status: Optional[OrderStatus] = OrderStatus.PENDING
    fees: Optional[Decimal] = None
    fill_price: Optional[Decimal] = None
    winning_strategy: Optional[str] = None
    strategy_votes: Optional[dict[str, str]] = None
    strategy_attributions: Optional[dict[str, float]] = None
    slippage: Optional[Decimal] = None
    decision_id: Optional[str] = None
    regime: Optional[str] = None
    rejection_reason: Optional[str] = None

    def model_dump_json(self) -> str:
        return RootModel[Order](self).model_dump_json()
