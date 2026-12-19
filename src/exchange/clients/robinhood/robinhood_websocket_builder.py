from __future__ import annotations

from typing import Any, Optional

from api.interfaces.timeframe import Timeframe
from src.core.interfaces.exchange_websocket_builder import ExchangeWebSocketBuilder
from src.core.interfaces.subscription_data import (
    SubscriptionData,
    SubscriptionVisibility,
)
from src.exchange.clients.robinhood.robinhood_candles import RobinhoodCandleProvider
from src.exchange.clients.robinhood.robinhood_mappers import (
    RobinhoodAccountBalanceMapper,
    RobinhoodMarketDataMapper,
    RobinhoodOrdersMapper,
)


class RobinhoodWebSocketBuilder(ExchangeWebSocketBuilder):
    """Subscription builder for native Robinhood Crypto REST polling streams."""

    def __init__(self) -> None:
        self._ticker_symbol: Optional[str] = None
        self._timeframe: Optional[Timeframe] = None
        self._type: Optional[str] = None
        self._visibility: SubscriptionVisibility = SubscriptionVisibility.PUBLIC

    def market_data(self, ticker_symbol: str) -> RobinhoodWebSocketBuilder:
        self._ticker_symbol = ticker_symbol
        self._timeframe = None
        self._type = "ticker"
        self._visibility = SubscriptionVisibility.PUBLIC
        return self

    def candles(
            self, ticker_symbol: str, timeframe: Timeframe
    ) -> RobinhoodWebSocketBuilder:
        if timeframe not in RobinhoodCandleProvider.TIMEFRAME_SECONDS:
            raise ValueError(
                f"Timeframe '{timeframe.value}' is not supported by Robinhood Crypto."
            )
        self._ticker_symbol = ticker_symbol
        self._timeframe = timeframe
        self._type = "candles"
        self._visibility = SubscriptionVisibility.PUBLIC
        return self

    def account_balance(self) -> RobinhoodWebSocketBuilder:
        self._ticker_symbol = None
        self._timeframe = None
        self._type = "balance"
        self._visibility = SubscriptionVisibility.PRIVATE
        return self

    def order_update(self, instrument_name: str) -> RobinhoodWebSocketBuilder:
        self._ticker_symbol = instrument_name
        self._timeframe = None
        self._type = "orders"
        self._visibility = SubscriptionVisibility.PRIVATE
        return self

    @property
    def key(self) -> Optional[str]:
        if not self._type:
            return None
        sub_key = f"{self._type}_{self._ticker_symbol}"
        if self._timeframe is not None:
            sub_key += f"_{self._timeframe.value}"
        return sub_key

    def get_subscription_data(self) -> SubscriptionData:
        sub_type = self._type
        target_symbol = self._ticker_symbol
        target_timeframe = self._timeframe.value if self._timeframe else None
        payload: dict[str, Any] = {
            "type": sub_type,
            "symbol": target_symbol,
            "timeframe": target_timeframe,
        }
        parser = self._build_parser(sub_type, target_symbol)

        def matches(data: dict) -> bool:
            if not isinstance(data, dict):
                return False
            if data.get("type") != sub_type:
                return False
            if target_symbol and data.get("symbol") != target_symbol:
                return False
            if target_timeframe and data.get("timeframe") != target_timeframe:
                return False
            return True

        return SubscriptionData(
            payload=payload,
            visibility=self._visibility,
            parser=parser,
            filter=matches,
        )

    @staticmethod
    def _build_parser(sub_type: Optional[str], ticker_symbol: Optional[str]):
        if sub_type == "ticker":
            mapper = RobinhoodMarketDataMapper(ticker_symbol)
            return lambda msg: mapper.map(msg["data"])
        if sub_type == "candles":
            return lambda msg: msg["data"]
        if sub_type == "balance":
            mapper = RobinhoodAccountBalanceMapper()
            return lambda msg: mapper.map(msg["data"])
        if sub_type == "orders":
            mapper = RobinhoodOrdersMapper()
            return lambda msg: mapper.map(msg["data"])
        raise ValueError(f"Unsupported Robinhood Crypto stream subscription: {sub_type}")

    def get_unsubscribe_payload(self, subscribe_payload: dict) -> dict:
        return {**subscribe_payload, "unsubscribe": True}
