from __future__ import annotations

import threading
from typing import Any, Callable, ClassVar, Optional

from api.interfaces.timeframe import Timeframe
from src.core.interfaces.auth_handler import AuthHandler
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_websocket_builder import ExchangeWebSocketBuilder
from src.core.interfaces.exchange_websocket_service import ExchangeWebSocketService
from src.core.interfaces.heartbeat_handler import HeartbeatHandler
from src.core.interfaces.subscription_data import (
    SubscriptionData,
    SubscriptionVisibility,
)
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ibkr.ibkr_mappers import (
    IBKRAccountBalanceMapper,
    IBKRCandleMapper,
    IBKRMarketDataMapper,
    IBKROrderMapper,
)
from src.exchange.clients.ibkr.ibkr_session import (
    IBKRSessionManager,
    IBKRSessionRegistry,
)
from src.exchange.clients.ibkr.ibkr_timeframe import IBKRTimeframeMapper
from src.exchange.clients.ibkr.ibkr_websocket_builder import IBKRWebSocketBuilder
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class IBKRWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    """Event-driven streaming adapter over the shared ib_async socket session."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            session_manager: Optional[IBKRSessionManager] = None,
    ) -> None:
        del credential_manager
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.INTERACTIVE_BROKERS.value
        )
        self._session = session_manager or IBKRSessionRegistry.get_or_create(
            self._provider
        )
        self._market_mapper = IBKRMarketDataMapper()
        self._candle_mapper = IBKRCandleMapper()
        self._order_mapper = IBKROrderMapper(provider_name=self._provider)

        self._lock = threading.RLock()
        self._callback: Optional[
            Callable[[str, SubscriptionVisibility, dict[str, Any]], None]
        ] = None
        self._subscriptions: dict[str, SubscriptionData] = {}
        self._ticker_by_con_id: dict[int, str] = {}
        self._active_tickers: dict[str, Any] = {}
        self._active_bar_lists: dict[str, Any] = {}
        self._events_wired = False
        self._is_running = False

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider

    @property
    def session_manager(self) -> IBKRSessionManager:
        """Return the shared IBKR socket session manager."""
        return self._session

    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        settings = self._session.settings
        return f"ibkr://{settings.host}:{settings.port}/{visibility.value}"

    def get_auth_request(self) -> dict[str, Any]:
        return {}

    def get_auth_handler(self) -> Optional[AuthHandler]:
        return None

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return None

    def builder(self) -> IBKRWebSocketBuilder:
        return IBKRWebSocketBuilder()

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Forward runtime gateway settings update to the shared IBKR session."""
        self._session.reload_credentials(credentials)

    def connect(
            self,
            callback: Callable[[str, SubscriptionVisibility, dict[str, Any]], None],
    ) -> None:
        with self._lock:
            self._callback = callback
            if self._is_running:
                return
            self._is_running = True

        self._session.add_reconnect_callback(self._handle_reconnect)
        self._session.add_error_callback(self._handle_error)
        self._session.add_auth_result_callback(self._handle_auth_result)
        self._session.add_resubscribe_callback(self._resubscribe_all)
        self._session.start()
        self.app_logger.info("Started IBKR streaming adapter for %s", self._provider)

    def disconnect(self) -> None:
        """Stop IBKR streaming subscriptions and release the shared socket session."""
        with self._lock:
            self._is_running = False
            self._active_tickers.clear()
            self._active_bar_lists.clear()
            self._ticker_by_con_id.clear()
        self._session.disconnect()

    def subscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._lock:
            if sub_id in self._subscriptions:
                return
            self._subscriptions[sub_id] = sub_data
            running = self._is_running

        if running:
            try:
                self._session.run_coro(
                    self._activate_subscription_async(sub_id, sub_data),
                    timeout=20.0,
                )
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Deferred IBKR subscription %s until gateway connects: %s",
                    sub_id,
                    exc,
                )

    def unsubscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._lock:
            self._subscriptions.pop(sub_id, None)
            ticker_obj = self._active_tickers.pop(sub_id, None)
            bar_list = self._active_bar_lists.pop(sub_id, None)
            if ticker_obj is not None:
                con_id = ticker_obj.contract.conId
                self._ticker_by_con_id.pop(con_id, None)

        ib = self._session.get_ib()
        if ib is None or not ib.isConnected():
            return
        if ticker_obj is not None:
            ib.cancelMktData(ticker_obj.contract)
        if bar_list is not None:
            ib.cancelHistoricalData(bar_list)

    def _wire_ib_events(self, ib: Any) -> None:
        with self._lock:
            if self._events_wired:
                return
            self._events_wired = True
        ib.pendingTickersEvent += self._on_pending_tickers
        ib.orderStatusEvent += self._on_order_update
        ib.execDetailsEvent += self._on_exec_details
        ib.accountValueEvent += self._on_account_value_event
        ib.positionEvent += self._on_position_event

    async def _activate_subscription_async(
            self, sub_id: str, sub_data: SubscriptionData
    ) -> None:
        ib = await self._session._connect_once_async()  # pylint: disable=protected-access
        self._wire_ib_events(ib)

        payload = sub_data.payload
        sub_type = payload.get("type")
        symbol = payload.get("symbol")

        if sub_type == "ticker" and symbol:
            await self._subscribe_ticker_async(ib, sub_id, str(symbol))
        elif sub_type == "candles" and symbol and payload.get("timeframe"):
            await self._subscribe_candles_async(
                ib, sub_id, str(symbol), Timeframe(str(payload["timeframe"]))
            )

    async def _subscribe_ticker_async(
            self, ib: Any, sub_id: str, symbol: str
    ) -> None:
        resolver = self._session.contract_resolver
        unqualified, _ = resolver.build_contract(symbol)
        details_list = await ib.reqContractDetailsAsync(unqualified)
        if not details_list:
            self.app_logger.warning(
                "Cannot subscribe IBKR ticker: failed to qualify %s", symbol
            )
            return
        contract = details_list[0].contract
        resolver.put_cached(symbol, contract, details_list[0])
        ticker = ib.reqMktData(contract, "", False, False)
        with self._lock:
            self._active_tickers[sub_id] = ticker
            self._ticker_by_con_id[contract.conId] = symbol

    async def _subscribe_candles_async(
            self, ib: Any, sub_id: str, symbol: str, timeframe: Timeframe
    ) -> None:
        resolver = self._session.contract_resolver
        unqualified, sec_type = resolver.build_contract(symbol)
        details_list = await ib.reqContractDetailsAsync(unqualified)
        if not details_list:
            return
        contract = details_list[0].contract
        resolver.put_cached(symbol, contract, details_list[0])
        cfg = resolver.get_config(symbol)
        use_rth = not (cfg.allow_extended_hours if cfg is not None else False)
        bar_size = IBKRTimeframeMapper.to_bar_size_setting(timeframe)
        what_to_show = resolver.what_to_show(sec_type)

        bars = await ib.reqHistoricalDataAsync(
            contract,
            endDateTime="",
            durationStr=IBKRTimeframeMapper.build_duration_str(
                IBKRTimeframeMapper.bar_seconds(timeframe) * 5,
                timeframe,
                limit=5,
            ),
            barSizeSetting=bar_size,
            whatToShow=what_to_show,
            useRTH=use_rth,
            formatDate=2,
            keepUpToDate=True,
        )

        def on_bar_update(bar_list: Any, has_new_bar: bool) -> None:
            del has_new_bar
            if not bar_list:
                return
            candles = self._candle_mapper.map(list(bar_list[-2:]))
            self._emit(
                SubscriptionVisibility.PUBLIC,
                {
                    "type": "candles",
                    "symbol": symbol,
                    "timeframe": timeframe.value,
                    "data": candles,
                },
            )

        bars.updateEvent += on_bar_update
        with self._lock:
            self._active_bar_lists[sub_id] = bars

    def _on_pending_tickers(self, tickers: set[Any]) -> None:
        for ticker in tickers:
            con_id = ticker.contract.conId
            with self._lock:
                symbol = self._ticker_by_con_id.get(con_id)
            if not symbol:
                continue
            try:
                market_data = self._market_mapper.map(ticker)
            except ValueError:
                continue
            if market_data.close_price <= 0:
                continue
            self._emit(
                SubscriptionVisibility.PUBLIC,
                {
                    "type": "ticker",
                    "symbol": symbol,
                    "timeframe": None,
                    "data": market_data,
                },
            )

    def _on_order_update(self, trade: Any) -> None:
        order_ref = str(trade.order.orderRef or "").strip()
        if order_ref:
            self._session.record_order_mapping(
                order_uuid=order_ref,
                order_id=trade.order.orderId,
                perm_id=trade.order.permId,
            )
        mapped = self._order_mapper.map(trade)
        self._emit(
            SubscriptionVisibility.PRIVATE,
            {
                "type": "orders",
                "symbol": mapped.ticker_symbol,
                "timeframe": None,
                "data": [mapped],
            },
        )

    def _on_exec_details(self, trade: Any, _fill: Any = None) -> None:
        self._on_order_update(trade)

    def _on_account_value_event(self, _account_value: Any = None) -> None:
        self._emit_current_balances()

    def _on_position_event(self, _position: Any = None) -> None:
        self._emit_current_balances()

    def _emit_current_balances(self) -> None:
        ib = self._session.get_ib()
        if ib is None or not ib.isConnected():
            return
        settings = self._session.settings
        mapper = IBKRAccountBalanceMapper(
            use_settled_cash=settings.use_settled_cash,
            account_id=settings.account_id,
        )
        balances = mapper.map({
            "account_values": ib.accountValues(settings.account_id or ""),
            "positions": ib.positions(settings.account_id or ""),
        })
        self._emit(
            SubscriptionVisibility.PRIVATE,
            {
                "type": "balance",
                "symbol": None,
                "timeframe": None,
                "data": balances,
            },
        )

    def _emit(self, visibility: SubscriptionVisibility, payload: dict[str, Any]) -> None:
        with self._lock:
            callback = self._callback
        if callback is not None:
            callback(self._provider, visibility, payload)

    def _resubscribe_all(self) -> None:
        with self._lock:
            subs = list(self._subscriptions.items())
            self._active_tickers.clear()
            self._active_bar_lists.clear()
            self._ticker_by_con_id.clear()
            self._events_wired = False

        for sub_id, sub_data in subs:
            try:
                self._session.run_coro(
                    self._activate_subscription_async(sub_id, sub_data),
                    timeout=20.0,
                )
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Failed to re-subscribe IBKR stream %s after reconnect: %s",
                    sub_id,
                    exc,
                )

    def _handle_reconnect(self) -> None:
        if self._on_reconnect is not None:
            self._on_reconnect()

    def _handle_error(self, exchange: str, operation: str, error_type: str) -> None:
        if self._on_error is not None:
            self._on_error(exchange, operation, error_type)

    def _handle_auth_result(
            self, exchange: str, authenticated: bool, code: int, message: str
    ) -> None:
        if self._on_auth_result is not None:
            self._on_auth_result(exchange, authenticated, code, message)

    @staticmethod
    def _build_sub_id(payload: dict[str, Any]) -> str:
        sub_id = f"{payload.get('type')}_{payload.get('symbol')}"
        if payload.get("timeframe"):
            sub_id += f"_{payload['timeframe']}"
        return sub_id
