from __future__ import annotations

import time
from decimal import Decimal
from typing import Optional

from api.interfaces.market_data import MarketData
from src.core.interfaces.trading_engine_proxy import TradingEngineProxy


class LiveSimulationMarketDataProvider:
    """Provides latest market data for simulations from recorded observations or runtime snapshots."""

    def __init__(self, trading_proxy: TradingEngineProxy) -> None:
        self._trading_proxy = trading_proxy

    def __call__(self, exchange: str, ticker_symbol: str) -> Optional[MarketData]:
        del exchange
        market_data_store = self._trading_proxy.get_market_data_store()
        if market_data_store is not None:
            latest = market_data_store.latest_observation(ticker_symbol)
            if latest is not None and latest.close_price > 0:
                return latest

        snapshot = self._trading_proxy.get_asset_snapshot(ticker_symbol)
        if (
            snapshot is not None
            and snapshot.latest_price is not None
            and snapshot.latest_price > 0
        ):
            price = Decimal(str(snapshot.latest_price))
            return MarketData(
                volume=Decimal("0"),
                high_price=price,
                low_price=price,
                close_price=price,
                timestamp=time.time(),
            )
        return None
