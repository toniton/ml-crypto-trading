from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, ClassVar, Optional

from ib_async import LimitOrder

from api.interfaces.fees import Fees
from api.interfaces.instrument_config import OrderTimeInForce
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import TradeAction
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ibkr.ibkr_contract_resolver import IBKRContractResolver
from src.exchange.clients.ibkr.ibkr_mappers import (
    IBKRAccountBalanceMapper,
    IBKRCandleMapper,
    IBKRInstrumentMetadataMapper,
    IBKRMarketDataMapper,
    IBKRNumberHelper,
    IBKROrderMapper,
)
from src.exchange.clients.ibkr.ibkr_rest_builder import (
    IBKREndpoint,
    IBKRRestBuilder,
)
from src.exchange.clients.ibkr.ibkr_session import (
    IBKRSessionManager,
    IBKRSessionRegistry,
)
from src.exchange.clients.ibkr.ibkr_timeframe import IBKRTimeframeMapper
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class IBKRRestService(ExchangeRestService, ApplicationLoggingMixin):
    """TWS / IB Gateway socket implementation of ExchangeRestService via ib_async."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            session_manager: Optional[IBKRSessionManager] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.INTERACTIVE_BROKERS.value
        )
        self._session = session_manager or IBKRSessionRegistry.get_or_create(
            self._provider
        )
        self._order_mapper = IBKROrderMapper(provider_name=self._provider)

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider

    @property
    def session_manager(self) -> IBKRSessionManager:
        return self._session

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh IBKR gateway connection settings at runtime."""
        self._session.reload_credentials(credentials)

    def builder(self) -> IBKRRestBuilder:
        settings = self._session.settings
        return IBKRRestBuilder(
            provider_name=self._provider,
            use_settled_cash=settings.use_settled_cash,
            account_id=settings.account_id,
        )

    def execute(self, builder: IBKRRestBuilder) -> R:
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, IBKREndpoint):
            raise ValueError("Invalid builder type for IBKRRestService")

        params = builder.get_params()
        op = endpoint.local_op

        if op in ("account_fees", "instrument_fees"):
            return self._compute_fees()
        if op == "market_data":
            return self._session.run_coro(
                self._fetch_market_data_async(str(params["ticker_symbol"]))
            )
        if op == "candles":
            return self._session.run_coro(
                self._fetch_candles_async(
                    ticker_symbol=str(params["ticker_symbol"]),
                    timeframe=params["timeframe"],
                    start_time=params.get("start_time"),
                    end_time=params.get("end_time"),
                    limit=params.get("limit"),
                )
            )
        if op == "account_balance":
            return self._session.run_coro(self._fetch_account_balance_async())
        if op == "instrument_metadata":
            return self._session.run_coro(
                self._fetch_instrument_metadata_async(str(params["ticker_symbol"]))
            )
        if op == "create_order":
            return self._session.run_coro(self._place_order_async(params))
        if op == "get_order":
            return self._session.run_coro(
                self._get_order_async(str(params["uuid"]))
            )
        if op == "get_open_orders":
            raw_symbol = params.get("ticker_symbol")
            return self._session.run_coro(
                self._get_open_orders_async(
                    str(raw_symbol) if raw_symbol else None
                )
            )
        if op == "cancel_order":
            return self._session.run_coro(
                self._cancel_order_async(str(params["uuid"]))
            )

        raise ValueError(f"Unsupported IBKR operation: '{op}'")

    def _compute_fees(self) -> Fees:
        settings = self._session.settings
        return Fees(
            maker_fee_pct=Decimal(settings.maker_fee_pct),
            taker_fee_pct=Decimal(settings.taker_fee_pct),
        )

    async def _resolve_contract_async(
            self, ib: Any, ticker_symbol: str
    ) -> tuple[Any, Any, Any]:
        resolver = self._session.contract_resolver
        cached = resolver.get_cached(ticker_symbol)
        unqualified, sec_type = resolver.build_contract(ticker_symbol)
        if cached is not None:
            return cached[0], cached[1], sec_type

        details_list = await ib.reqContractDetailsAsync(unqualified)
        if not details_list:
            return unqualified, None, sec_type
        details = details_list[0]
        qualified = details.contract
        resolver.put_cached(ticker_symbol, qualified, details)
        return qualified, details, sec_type

    async def _fetch_market_data_async(self, ticker_symbol: str) -> Any:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        contract, details, _ = await self._resolve_contract_async(ib, ticker_symbol)
        if details is None:
            raise RuntimeError(
                f"Unable to qualify IBKR contract for '{ticker_symbol}'."
            )

        for existing in ib.tickers():
            if existing.contract.conId == contract.conId and contract.conId > 0:
                return IBKRMarketDataMapper().map(existing)

        ticker = ib.reqMktData(contract, "", True, False)
        await asyncio.sleep(1.5)
        return IBKRMarketDataMapper().map(ticker)

    async def _fetch_candles_async(
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> Any:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        contract, details, sec_type = await self._resolve_contract_async(
            ib, ticker_symbol
        )
        if details is None:
            return []

        cfg = self._session.contract_resolver.get_config(ticker_symbol)
        use_rth = not (cfg.allow_extended_hours if cfg is not None else False)
        what_to_show = self._session.contract_resolver.what_to_show(sec_type)
        bar_size = IBKRTimeframeMapper.to_bar_size_setting(timeframe)
        bar_secs = IBKRTimeframeMapper.bar_seconds(timeframe)

        if end_time is not None:
            end_dt = datetime.fromtimestamp(float(end_time), tz=timezone.utc)
            end_str = end_dt.strftime("%Y%m%d %H:%M:%S UTC")
        else:
            end_str = ""

        if start_time is not None and end_time is not None:
            span = max(float(end_time) - float(start_time), float(bar_secs))
        elif limit is not None and limit > 0:
            span = float(limit) * bar_secs
        else:
            span = float(bar_secs) * 100.0

        duration_str = IBKRTimeframeMapper.build_duration_str(
            span, timeframe, limit=limit
        )
        cache_key = (contract.conId, end_str, duration_str, bar_size, what_to_show, use_rth)
        hit, cached_bars = self._session.pacer.get_cached(cache_key)
        if hit:
            return IBKRCandleMapper().map(cached_bars)

        wait_seconds = self._session.pacer.acquire_wait_seconds()
        if wait_seconds > 0:
            self.app_logger.warning(
                "IBKR historical pacing active; waiting %.2fs for %s %s",
                wait_seconds,
                ticker_symbol,
                bar_size,
            )
            await asyncio.sleep(wait_seconds)

        bars = await ib.reqHistoricalDataAsync(
            contract,
            endDateTime=end_str,
            durationStr=duration_str,
            barSizeSetting=bar_size,
            whatToShow=what_to_show,
            useRTH=use_rth,
            formatDate=2,
        )
        self._session.pacer.put_cached(cache_key, bars)
        candles = IBKRCandleMapper().map(bars)
        if limit is not None and limit > 0 and len(candles) > limit:
            candles = candles[-limit:]
        return candles

    async def _fetch_account_balance_async(self) -> Any:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        settings = self._session.settings
        account_values = ib.accountValues(settings.account_id or "")
        positions = ib.positions(settings.account_id or "")
        mapper = IBKRAccountBalanceMapper(
            use_settled_cash=settings.use_settled_cash,
            account_id=settings.account_id,
        )
        return mapper.map({
            "account_values": account_values,
            "positions": positions,
        })

    async def _fetch_instrument_metadata_async(self, ticker_symbol: str) -> Any:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        _, details, _ = await self._resolve_contract_async(ib, ticker_symbol)
        if details is None:
            return None
        cfg = self._session.contract_resolver.get_config(ticker_symbol)
        mapper = IBKRInstrumentMetadataMapper(
            provider_name=self._provider,
            allow_fractional=cfg.allow_fractional if cfg is not None else False,
        )
        return mapper.map(details)

    async def _place_order_async(self, params: dict[str, Any]) -> None:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        ticker_symbol = str(params["ticker_symbol"])
        order_uuid = str(params["uuid"])
        qty_dec = Decimal(str(params["quantity"]))
        raw_price = Decimal(str(params["price"]))
        trade_action: TradeAction = params["trade_action"]

        contract, details, _ = await self._resolve_contract_async(ib, ticker_symbol)
        if details is None:
            raise RuntimeError(
                f"Unable to qualify IBKR contract for '{ticker_symbol}'."
            )

        cfg = self._session.contract_resolver.get_config(ticker_symbol)
        is_fractional = qty_dec != qty_dec.to_integral_value()
        order_tif = (
            cfg.order_tif.value if cfg is not None else OrderTimeInForce.DAY.value
        )
        if is_fractional and order_tif == OrderTimeInForce.GTC.value:
            raise ValueError(
                "IBKR does not allow GTC orders for fractional quantities; use DAY."
            )

        min_tick = IBKRNumberHelper.to_decimal(details.minTick, Decimal("0.01"))
        rounded_price = self._round_to_tick(raw_price, min_tick or Decimal("0.01"))
        allow_extended = cfg.allow_extended_hours if cfg is not None else False
        settings = self._session.settings

        ib_order = LimitOrder(
            action=trade_action.value,
            totalQuantity=float(qty_dec),
            lmtPrice=float(rounded_price),
            tif=order_tif,
            outsideRth=allow_extended,
            orderRef=order_uuid,
            account=settings.account_id or "",
        )
        trade = ib.placeOrder(contract, ib_order)
        self._session.record_order_mapping(
            order_uuid=order_uuid,
            order_id=trade.order.orderId,
            perm_id=trade.order.permId,
        )

    @staticmethod
    def _round_to_tick(price: Decimal, min_tick: Decimal) -> Decimal:
        if min_tick <= Decimal("0"):
            return price
        steps = (price / min_tick).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return steps * min_tick

    async def _find_trade_async(self, ib: Any, order_uuid: str) -> Optional[Any]:
        target_order_id = self._session.resolve_order_id(order_uuid)
        for trade in ib.openTrades():
            self._record_trade_mapping(trade)
            if self._matches_order(trade, order_uuid, target_order_id):
                return trade

        completed = await ib.reqCompletedOrdersAsync(apiOnly=False)
        for trade in completed or []:
            self._record_trade_mapping(trade)
            if self._matches_order(trade, order_uuid, target_order_id):
                return trade
        return None

    def _record_trade_mapping(self, trade: Any) -> None:
        order_ref = str(trade.order.orderRef or "").strip()
        if order_ref:
            self._session.record_order_mapping(
                order_uuid=order_ref,
                order_id=trade.order.orderId,
                perm_id=trade.order.permId,
            )

    @staticmethod
    def _matches_order(
            trade: Any,
            order_uuid: str,
            target_order_id: Optional[int],
    ) -> bool:
        if str(trade.order.orderRef or "").strip() == order_uuid:
            return True
        if target_order_id is not None and trade.order.orderId == target_order_id:
            return True
        if str(trade.order.permId or "") == order_uuid:
            return True
        return False

    async def _get_order_async(self, order_uuid: str) -> Any:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        trade = await self._find_trade_async(ib, order_uuid)
        if trade is None:
            return None
        return self._order_mapper.map(trade)

    async def _get_open_orders_async(
            self, ticker_symbol: Optional[str] = None
    ) -> list[Any]:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        target = (
            IBKRContractResolver.normalize_symbol(ticker_symbol)
            if ticker_symbol
            else None
        )
        orders: list[Any] = []
        for trade in ib.openTrades():
            self._record_trade_mapping(trade)
            mapped = self._order_mapper.map(trade)
            if target and mapped.ticker_symbol != target:
                continue
            orders.append(mapped)
        return orders

    async def _cancel_order_async(self, order_uuid: str) -> None:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        trade = await self._find_trade_async(ib, order_uuid)
        if trade is None:
            self.app_logger.warning(
                "IBKR order %s not found for cancellation.", order_uuid
            )
            return
        ib.cancelOrder(trade.order)
