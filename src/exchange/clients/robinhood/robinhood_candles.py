from __future__ import annotations

from decimal import Decimal
import threading
from typing import ClassVar, Optional

import ccxt

from api.interfaces.candle import Candle
from api.interfaces.timeframe import Timeframe
from src.exchange.clients.robinhood.robinhood_symbol import RobinhoodSymbol
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class RobinhoodCandleProvider(ApplicationLoggingMixin):
    """Synthesizes OHLCV candles from Robinhood quotes with optional CCXT backfill."""

    DEFAULT_SOURCE_EXCHANGE: ClassVar[str] = "coinbase"
    MAX_BUCKETS_PER_SERIES: ClassVar[int] = 1_000
    _DISABLED_TOKENS: ClassVar[set[str]] = {"", "none", "off", "disabled"}

    TIMEFRAME_SECONDS: ClassVar[dict[Timeframe, int]] = {
        Timeframe.MIN1: 60,
        Timeframe.MIN5: 300,
        Timeframe.MIN15: 900,
        Timeframe.MIN30: 1_800,
        Timeframe.HOUR1: 3_600,
        Timeframe.HOUR2: 7_200,
        Timeframe.HOUR4: 14_400,
        Timeframe.HOUR12: 43_200,
        Timeframe.DAY1: 86_400,
        Timeframe.DAY7: 604_800,
        Timeframe.MON1: 2_592_000,
    }

    CCXT_TIMEFRAMES: ClassVar[dict[Timeframe, str]] = {
        Timeframe.MIN1: "1m",
        Timeframe.MIN5: "5m",
        Timeframe.MIN15: "15m",
        Timeframe.MIN30: "30m",
        Timeframe.HOUR1: "1h",
        Timeframe.HOUR2: "2h",
        Timeframe.HOUR4: "4h",
        Timeframe.HOUR12: "12h",
        Timeframe.DAY1: "1d",
        Timeframe.DAY7: "1w",
        Timeframe.MON1: "1M",
    }

    _CCXT_PUBLIC_CLASSES: ClassVar[dict[str, type]] = {
        "coinbase": ccxt.coinbase,
        "kraken": ccxt.kraken,
        "binance": ccxt.binance,
        "bybit": ccxt.bybit,
        "kucoin": ccxt.kucoin,
    }

    def __init__(self, source_exchange: Optional[str] = DEFAULT_SOURCE_EXCHANGE) -> None:
        self._lock = threading.RLock()
        self._source_exchange = self._normalize_source(source_exchange)
        self._ccxt_client: Optional[ccxt.Exchange] = None
        self._tracked_timeframes: dict[str, set[Timeframe]] = {}
        self._buckets: dict[tuple[str, Timeframe], dict[float, Candle]] = {}

    @classmethod
    def _normalize_source(cls, source_exchange: Optional[str]) -> Optional[str]:
        if source_exchange is None:
            return None
        normalized = source_exchange.strip().lower()
        if normalized.startswith("ccxt_"):
            normalized = normalized[5:]
        if normalized in cls._DISABLED_TOKENS:
            return None
        return normalized

    @property
    def source_exchange(self) -> Optional[str]:
        """Return active public reference exchange name for OHLCV backfill."""
        with self._lock:
            return self._source_exchange

    def set_source_exchange(self, source_exchange: Optional[str]) -> None:
        """Update optional public reference exchange used for historical OHLCV."""
        normalized = self._normalize_source(source_exchange)
        with self._lock:
            if normalized != self._source_exchange:
                self._source_exchange = normalized
                self._ccxt_client = None

    def register_series(self, ticker_symbol: str, timeframe: Timeframe) -> None:
        """Track a (symbol, timeframe) pair for live synthetic candle aggregation."""
        canonical = RobinhoodSymbol.to_canonical_symbol(ticker_symbol)
        with self._lock:
            self._tracked_timeframes.setdefault(canonical, set()).add(timeframe)

    def record_quote(
            self, ticker_symbol: str, price: Decimal, timestamp: float
    ) -> None:
        """Fold a live Robinhood quote into active OHLCV buckets for tracked series."""
        if price <= Decimal("0") or timestamp <= 0:
            return
        canonical = RobinhoodSymbol.to_canonical_symbol(ticker_symbol)
        with self._lock:
            timeframes = set(self._tracked_timeframes.get(canonical, set()))
            if not timeframes:
                return
            for timeframe in timeframes:
                step = self.TIMEFRAME_SECONDS.get(timeframe)
                if step is None:
                    continue
                bucket_start = float(int(timestamp // step) * step)
                key = (canonical, timeframe)
                series = self._buckets.setdefault(key, {})
                existing = series.get(bucket_start)
                if existing is None:
                    series[bucket_start] = Candle(
                        open=price,
                        high=price,
                        low=price,
                        close=price,
                        start_time=bucket_start,
                        volume=Decimal("0"),
                    )
                else:
                    series[bucket_start] = Candle(
                        open=existing.open,
                        high=max(existing.high, price),
                        low=min(existing.low, price),
                        close=price,
                        start_time=bucket_start,
                        volume=existing.volume,
                    )
                if len(series) > self.MAX_BUCKETS_PER_SERIES:
                    oldest_key = min(series.keys())
                    del series[oldest_key]

    def get_candles(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> list[Candle]:
        """Return merged historical backfill and live synthetic OHLCV candles."""
        canonical = RobinhoodSymbol.to_canonical_symbol(ticker_symbol)
        self.register_series(canonical, timeframe)

        merged: dict[float, Candle] = {}
        for candle in self._fetch_reference_candles(
                canonical, timeframe, start_time, end_time, limit
        ):
            merged[candle.start_time] = candle

        with self._lock:
            for bucket_ts, candle in self._buckets.get(
                    (canonical, timeframe), {}
            ).items():
                if start_time is not None and bucket_ts < start_time:
                    continue
                if end_time is not None and bucket_ts > end_time:
                    continue
                merged[bucket_ts] = candle

        ordered = [merged[bucket_ts] for bucket_ts in sorted(merged)]
        if limit is not None and 0 < limit < len(ordered):
            return ordered[len(ordered) - limit:]
        return ordered

    def _get_ccxt_client(self) -> Optional[ccxt.Exchange]:
        with self._lock:
            if self._source_exchange is None:
                return None
            if self._ccxt_client is not None:
                return self._ccxt_client
            exchange_cls = self._CCXT_PUBLIC_CLASSES.get(self._source_exchange)
            if exchange_cls is None:
                self.app_logger.warning(
                    "Unsupported Robinhood candle source exchange: %s",
                    self._source_exchange,
                )
                return None
            self._ccxt_client = exchange_cls({"enableRateLimit": True})
            return self._ccxt_client

    def _fetch_reference_candles(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            canonical_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float],
            end_time: Optional[float],
            limit: Optional[int],
    ) -> list[Candle]:
        client = self._get_ccxt_client()
        ccxt_tf = self.CCXT_TIMEFRAMES.get(timeframe)
        if client is None or ccxt_tf is None:
            return []

        ccxt_symbol = RobinhoodSymbol.to_ccxt_symbol(canonical_symbol)
        since_ms = int(start_time * 1_000) if start_time is not None else None
        try:
            raw_ohlcv = client.fetch_ohlcv(
                ccxt_symbol,
                timeframe=ccxt_tf,
                since=since_ms,
                limit=limit,
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Robinhood reference candle fetch failed (%s %s via %s): %s",
                canonical_symbol,
                timeframe.value,
                self._source_exchange,
                exc,
            )
            return []

        candles: list[Candle] = []
        for row in raw_ohlcv or []:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            ts_sec = float(row[0]) / 1_000.0
            if start_time is not None and ts_sec < start_time:
                continue
            if end_time is not None and ts_sec > end_time:
                continue
            candles.append(
                Candle(
                    open=Decimal(str(row[1])),
                    high=Decimal(str(row[2])),
                    low=Decimal(str(row[3])),
                    close=Decimal(str(row[4])),
                    start_time=ts_sec,
                    volume=Decimal(str(row[5])),
                )
            )
        return candles
