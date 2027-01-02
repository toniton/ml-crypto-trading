from __future__ import annotations
# pylint: disable=duplicate-code

import abc
from abc import ABC
from enum import Enum
from typing import Any, Optional

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.fees import Fees
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import TradeAction


class ExchangeProvidersEnum(Enum):
    CRYPTO_DOT_COM = "CRYPTO_DOT_COM"
    CCXT_BINANCE = "CCXT_BINANCE"
    CCXT_KRAKEN = "CCXT_KRAKEN"
    CCXT_COINBASE = "CCXT_COINBASE"
    CCXT_BYBIT = "CCXT_BYBIT"
    CCXT_KUCOIN = "CCXT_KUCOIN"
    REVOLUT_X = "REVOLUT_X"
    ALPACA = "ALPACA"
    INTERACTIVE_BROKERS = "INTERACTIVE_BROKERS"
    BACKTEST = "BACKTEST"


class ExchangeRestManager(ABC):
    @abc.abstractmethod
    def get_market_data(self, exchange: str, ticker_symbol: str) -> MarketData:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_account_balance(self, exchange: str, force_refresh: bool = False) -> list[AccountBalance]:
        raise NotImplementedError()


    @abc.abstractmethod
    def get_account_fees(self, exchange: str) -> Fees:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_instrument_fees(self, exchange: str, ticker_symbol: str) -> Fees:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_instrument_metadata(
            self, exchange: str, ticker_symbol: str
    ) -> Optional[InstrumentMetadata]:
        raise NotImplementedError()

    @abc.abstractmethod
    def place_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self, exchange: str,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: str,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_order(
            self, exchange: str,
            uuid: str
    ) -> Order:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_open_orders(
            self, exchange: str,
            ticker_symbol: str = None
    ) -> list[Order]:
        raise NotImplementedError()

    @abc.abstractmethod
    def cancel_order(
            self, exchange: str,
            uuid: str
    ) -> None:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_candles(
            self,
            exchange: str,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> list[Candle]:
        raise NotImplementedError()
