import asyncio
import base64
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import OrderStatus, TradeAction
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from src.configuration.environment_config import RevolutXCredentials
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.revolutx.revolutx_mappers import RevolutXMarketDataMapper
from src.exchange.clients.revolutx.revolutx_rest_builder import RevolutXRestBuilder
from src.exchange.clients.revolutx.revolutx_rest_service import RevolutXRestService
from src.exchange.clients.revolutx.revolutx_signer import (
    RevolutXSigner,
    RevolutXSigningPayload,
)
from src.exchange.clients.revolutx.revolutx_websocket_service import (
    RevolutXWebSocketService,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.trading.helpers.request_helper import RequestHelper
from websockets.exceptions import InvalidStatus
from websockets.http11 import Headers as WsHeaders
from websockets.http11 import Response as WsResponse


def _generate_ed25519_keypair() -> tuple[Ed25519PrivateKey, str]:
    private_key = Ed25519PrivateKey.generate()
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    return private_key, pem


class TestRevolutXSigner(unittest.TestCase):
    def test_sign_headers_produces_verifiable_ed25519_signature(self) -> None:
        priv_key, pem = _generate_ed25519_keypair()
        payload = RevolutXSigningPayload(
            method="POST",
            request_path="/api/1.0/orders",
            query_string="",
            body='{"symbol":"BTC-USD"}',
            timestamp_ms=1700000000123,
        )

        headers = RevolutXSigner.sign_headers("revx-api-key", pem, payload)

        assert headers["X-Revx-API-Key"] == "revx-api-key"
        assert headers["X-Revx-Timestamp"] == "1700000000123"
        assert headers["Content-Type"] == "application/json"

        raw_sig = base64.b64decode(headers["X-Revx-Signature"])
        expected_msg = b'1700000000123POST/api/1.0/orders{"symbol":"BTC-USD"}'
        priv_key.public_key().verify(raw_sig, expected_msg)

    def test_revolutx_credentials_resolves_secret_key_path(self) -> None:
        _, pem = _generate_ed25519_keypair()
        with tempfile.TemporaryDirectory() as tmp_dir:
            pem_file = Path(tmp_dir) / "revolutx_ed25519.pem"
            pem_file.write_text(f"{pem}\n", encoding="utf-8")
            creds = RevolutXCredentials(
                api_key="revx-key",
                secret_key_path=str(pem_file),
            )
            assert creds.resolve_secret_key() == pem.strip()


class TestRevolutXRestService(unittest.TestCase):
    def setUp(self) -> None:
        self.priv_key, self.pem = _generate_ed25519_keypair()
        self.cred_manager = MagicMock()
        self.cred_manager.resolve_credentials.return_value = ResolvedExchangeCredentials(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            api_key="revx-api-key",
            secret_key=self.pem,
            extra_config={"region": "EEA"},
            source="database",
        )
        self.service = RevolutXRestService(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            credential_manager=self.cred_manager,
        )

    @patch("src.exchange.clients.revolutx.revolutx_rest_service.RequestHelper.execute_request")
    def test_market_data_injects_region_and_maps_decimals(self, mock_exec: MagicMock) -> None:
        mock_exec.return_value = {
            "data": [
                {
                    "symbol": "BTC/USD",
                    "bid": "99950.25",
                    "ask": "100050.75",
                    "last_price": "100000.50",
                    "low_24h": "98000.00",
                    "high_24h": "102000.00",
                    "volume_24h": "42.125",
                }
            ],
            "metadata": {"timestamp": 1700000000000},
        }

        builder = self.service.builder().market_data("BTC_USD")
        market = self.service.execute(builder)

        req = mock_exec.call_args[0][0]
        assert "/1.0/public/tickers?" in req.full_url
        assert "symbols=BTC-USD" in req.full_url
        assert "region=EEA" in req.full_url
        assert market is not None
        assert market.close_price == Decimal("100000.50")
        assert market.bid_price == Decimal("99950.25")
        assert market.ask_price == Decimal("100050.75")
        assert market.volume == Decimal("42.125")
        assert market.timestamp == 1700000000.0

    def test_market_data_batch_deduplicates_and_rejects_empty(self) -> None:
        builder = self.service.builder().market_data_batch(
            ["BTC_USD", "ETH_USD", "BTC-USD", " "]
        )
        req = builder.build_request("https://revx.revolut.com/api")
        assert req.full_url.endswith("/1.0/public/tickers?symbols=BTC-USD%2CETH-USD")

        with self.assertRaises(ValueError):
            self.service.builder().market_data_batch(["", "  "])

    def test_candles_rejects_unsupported_timeframe(self) -> None:
        with self.assertRaises(ValueError):
            self.service.builder().candles("BTC_USD", Timeframe.HOUR2)

    @patch("src.exchange.clients.revolutx.revolutx_rest_service.RequestHelper.execute_request")
    def test_candles_chunks_multi_week_ranges_and_deduplicates(self, mock_exec: MagicMock) -> None:
        eight_days_sec = 8 * 24 * 60 * 60
        start_sec = 1700000000
        end_sec = start_sec + eight_days_sec
        mock_exec.side_effect = [
            {
                "data": [
                    {
                        "start": (start_sec + 60) * 1000,
                        "open": "100",
                        "high": "105",
                        "low": "99",
                        "close": "104",
                        "volume": "2.5",
                    },
                    {
                        "start": start_sec * 1000,
                        "open": "98",
                        "high": "101",
                        "low": "97",
                        "close": "100",
                        "volume": "1.5",
                    },
                ]
            },
            {
                "data": [
                    {
                        "start": (start_sec + 60) * 1000,
                        "open": "100",
                        "high": "105",
                        "low": "99",
                        "close": "104",
                        "volume": "2.5",
                    },
                    {
                        "start": end_sec * 1000,
                        "open": "104",
                        "high": "106",
                        "low": "103",
                        "close": "105",
                        "volume": "3.0",
                    },
                ]
            },
        ]

        builder = self.service.builder().candles(
            "BTC_USD",
            Timeframe.MIN1,
            start_time=float(start_sec),
            end_time=float(end_sec),
        )
        candles = self.service.execute(builder)

        assert mock_exec.call_count == 2
        assert [c.start_time for c in candles] == [
            float(start_sec),
            float(start_sec + 60),
            float(end_sec),
        ]
        assert candles[2].volume == Decimal("3.0")

    @patch("src.exchange.clients.revolutx.revolutx_rest_service.RequestHelper.execute_request")
    def test_account_balance_handles_list_payload(self, mock_exec: MagicMock) -> None:
        mock_exec.return_value = [
            {"currency": "BTC", "available": "1.25", "reserved": "0.10", "total": "1.35"},
            {"currency": "USD", "available": "0", "reserved": "0", "total": "0"},
            {"currency": "EUR", "available": "500.50", "reserved": "0", "total": "500.50"},
        ]

        builder = self.service.builder().account_balance()
        balances = self.service.execute(builder)

        assert [(b.currency, b.available_balance) for b in balances] == [
            ("BTC", Decimal("1.25")),
            ("EUR", Decimal("500.50")),
        ]
        req = mock_exec.call_args[0][0]
        headers_lower = {k.lower(): v for k, v in req.header_items()}
        assert headers_lower["x-revx-api-key"] == "revx-api-key"
        assert "x-revx-signature" in headers_lower

    def test_fees_fallback_and_reload_override(self) -> None:
        default_fees = self.service.execute(self.service.builder().instrument_fees("BTC_USD"))
        assert default_fees.maker_fee_pct == Decimal("0.00")
        assert default_fees.taker_fee_pct == Decimal("0.09")

        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider=ExchangeProvidersEnum.REVOLUT_X.value,
                api_key="new-key",
                secret_key=self.pem,
                extra_config={"maker_fee_pct": "0.02", "taker_fee_pct": "0.05"},
                source="database",
            )
        )
        overridden = self.service.execute(self.service.builder().account_fees())
        assert overridden.maker_fee_pct == Decimal("0.02")
        assert overridden.taker_fee_pct == Decimal("0.05")

    @patch("src.exchange.clients.revolutx.revolutx_rest_service.RequestHelper.execute_request")
    def test_instrument_metadata_uses_cache(self, mock_exec: MagicMock) -> None:
        mock_exec.return_value = {
            "BTC/USD": {
                "base": "BTC",
                "quote": "USD",
                "base_step": "0.0000001",
                "quote_step": "0.01",
                "min_order_size": "0.00001",
                "min_order_size_quote": "1.00",
                "status": "active",
            }
        }

        meta_first = self.service.execute(
            self.service.builder().instrument_metadata("BTC_USD")
        )
        meta_second = self.service.execute(
            self.service.builder().instrument_metadata("BTC_USD")
        )

        assert mock_exec.call_count == 1
        assert meta_first is not None and meta_second is not None
        assert meta_first.quantity_precision == 7
        assert meta_first.price_precision == 2
        assert meta_first.min_quantity == Decimal("0.00001")
        assert meta_first.min_notional == Decimal("1.00")

    @patch("src.exchange.clients.revolutx.revolutx_rest_service.RequestHelper.execute_request")
    def test_order_lifecycle_and_venue_order_id_resolution(
            self, mock_exec: MagicMock
    ) -> None:
        mock_exec.return_value = {
            "data": [
                {
                    "venue_order_id": "venue-100",
                    "client_order_id": "client-100",
                    "state": "new",
                }
            ]
        }
        create_builder = self.service.builder().create_order(
            uuid="client-100",
            ticker_symbol="BTC_USD",
            quantity="0.01",
            price=Decimal("50000"),
            trade_action=TradeAction.BUY,
        )
        self.service.execute(create_builder)
        post_req = mock_exec.call_args[0][0]
        sent_body = json.loads(post_req.data.decode("utf-8"))
        assert sent_body["client_order_id"] == "client-100"
        assert sent_body["symbol"] == "BTC-USD"
        assert sent_body["order_configuration"]["limit"]["base_size"] == "0.01"
        assert "time_in_force" not in sent_body["order_configuration"]["limit"]

        mock_exec.return_value = {
            "data": {
                "id": "venue-100",
                "client_order_id": "client-100",
                "symbol": "BTC/USD",
                "side": "buy",
                "price": "50000.00",
                "quantity": "0.01",
                "status": "filled",
                "average_fill_price": "49990.00",
                "total_fee": "0.45",
                "created_date": 1700000000000,
                "updated_date": 1700000010000,
            }
        }
        fetched = self.service.execute(self.service.builder().get_order("client-100"))
        assert fetched is not None
        assert fetched.uuid == "client-100"
        assert fetched.status == OrderStatus.COMPLETED
        assert fetched.fill_price == Decimal("49990.00")
        assert mock_exec.call_args[0][0].full_url.endswith("/1.0/orders/venue-100")

        # Simulate cache miss on cancel_order
        self.service._client_to_venue_order_id.clear()
        mock_exec.side_effect = [
            {"data": [{"id": "venue-200", "client_order_id": "client-200"}]},
            {},
        ]
        self.service.execute(self.service.builder().cancel_order("client-200"))
        cancel_req = mock_exec.call_args_list[-1][0][0]
        assert cancel_req.get_method() == "DELETE"
        assert cancel_req.full_url.endswith("/1.0/orders/venue-200")

    def test_request_helper_handles_empty_204_response(self) -> None:
        mock_response = MagicMock()
        mock_response.__enter__.return_value = mock_response
        mock_response.status = 204
        mock_response.read.return_value = b""
        with patch(
                "src.trading.helpers.request_helper.urlopen",
                return_value=mock_response,
        ):
            req = RevolutXRestBuilder().market_data("BTC_USD").build_request(
                "https://revx.revolut.com/api"
            )
            assert RequestHelper.execute_request(req) == {}


class TestRevolutXWebSocketService(unittest.IsolatedAsyncioTestCase):
    def _build_service(self, api_key: str | None = None, pem: str | None = None):
        cred_manager = MagicMock()
        cred_manager.resolve_credentials.return_value = ResolvedExchangeCredentials(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            api_key=api_key,
            secret_key=pem,
            extra_config={"region": "EEA"},
            source="database" if api_key else "none",
        )
        rest_service = RevolutXRestService(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            credential_manager=cred_manager,
        )
        return RevolutXWebSocketService(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            rest_service=rest_service,
        )

    async def test_polls_ticker_and_parses_via_builder(self) -> None:
        service = self._build_service()
        builder = service.builder().market_data("BTC_USD")
        sub_data = builder.get_subscription_data()
        service._is_running = True
        callback = MagicMock()
        service._callback = callback

        def fake_execute_raw(_builder):
            service._is_running = False
            return {
                "data": [
                    {
                        "symbol": "BTC/USD",
                        "last_price": "101000.00",
                        "high_24h": "102000.00",
                        "low_24h": "99000.00",
                        "volume_24h": "10.0",
                    }
                ],
                "metadata": {"timestamp": 1700000000000},
            }

        service._rest_service.execute_raw = MagicMock(side_effect=fake_execute_raw)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await service._poll_subscription(sub_data)

        callback.assert_called_once()
        provider, visibility, wrapped = callback.call_args[0]
        assert provider == "REVOLUT_X"
        assert visibility == SubscriptionVisibility.PUBLIC
        assert sub_data.matches(wrapped) is True
        market = sub_data.parse(wrapped)
        assert market is not None
        assert market.close_price == Decimal("101000.00")

    async def test_polls_orders_and_emits_only_changed_orders(self) -> None:
        _, pem = _generate_ed25519_keypair()
        service = self._build_service(api_key="revx-key", pem=pem)
        builder = service.builder().order_update("BTC_USD")
        sub_data = builder.get_subscription_data()
        service._is_running = True
        callback = MagicMock()
        service._callback = callback

        call_count = 0

        def fake_execute_raw(req_builder):
            nonlocal call_count
            call_count += 1
            op = req_builder.get_endpoint().local_op
            if call_count >= 2:
                service._is_running = False
            if op == "get_open_orders":
                return {
                    "data": [
                        {
                            "id": "v1",
                            "client_order_id": "c1",
                            "symbol": "BTC/USD",
                            "side": "buy",
                            "price": "100000",
                            "quantity": "0.1",
                            "status": "new",
                            "filled_quantity": "0",
                            "created_date": 1700000000000,
                            "updated_date": 1700000001000,
                        }
                    ]
                }
            return {
                "data": [
                    {
                        "id": "v2",
                        "client_order_id": "c2",
                        "symbol": "BTC/USD",
                        "side": "sell",
                        "price": "102000",
                        "quantity": "0.2",
                        "status": "filled",
                        "filled_quantity": "0.2",
                        "created_date": 1700000000000,
                        "updated_date": 1700000002000,
                    }
                ]
            }

        service._rest_service.execute_raw = MagicMock(side_effect=fake_execute_raw)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await service._poll_subscription(sub_data)

        callback.assert_called_once()
        _, visibility, wrapped = callback.call_args[0]
        assert visibility == SubscriptionVisibility.PRIVATE
        assert sub_data.matches(wrapped) is True
        orders = sub_data.parse(wrapped)
        assert [order.uuid for order in orders] == ["c1", "c2"]
        assert orders[1].status == OrderStatus.COMPLETED

    async def test_polls_candles_and_validates_timeframe(self) -> None:
        service = self._build_service()
        with self.assertRaises(ValueError):
            service.builder().candles("BTC_USD", Timeframe.HOUR2)

        builder = service.builder().candles("BTC_USD", Timeframe.MIN5)
        sub_data = builder.get_subscription_data()
        service._is_running = True
        callback = MagicMock()
        service._callback = callback

        def fake_execute_raw(_builder):
            service._is_running = False
            return {
                "data": [
                    {
                        "start": 1700000000000,
                        "open": "100",
                        "high": "105",
                        "low": "98",
                        "close": "104",
                        "volume": "3.2",
                    }
                ]
            }

        service._rest_service.execute_raw = MagicMock(side_effect=fake_execute_raw)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await service._poll_subscription(sub_data)

        callback.assert_called_once()
        _, visibility, wrapped = callback.call_args[0]
        assert visibility == SubscriptionVisibility.PUBLIC
        candles = sub_data.parse(wrapped)
        assert len(candles) == 1
        assert candles[0].close == Decimal("104")
        assert candles[0].volume == Decimal("3.2")

    async def test_polls_balance_waits_without_credentials_and_resumes_on_reload(self) -> None:
        _, pem = _generate_ed25519_keypair()
        service = self._build_service()
        builder = service.builder().account_balance()
        sub_data = builder.get_subscription_data()
        service._is_running = True
        callback = MagicMock()
        service._callback = callback

        def fake_execute_raw(_builder):
            service._is_running = False
            return [{"currency": "USD", "available": "1500.25"}]

        service._rest_service.execute_raw = MagicMock(side_effect=fake_execute_raw)

        sleep_calls = 0

        async def fake_sleep(_seconds: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 1:
                service.reload_credentials(
                    ResolvedExchangeCredentials(
                        provider=ExchangeProvidersEnum.REVOLUT_X.value,
                        api_key="reloaded-key",
                        secret_key=pem,
                        source="database",
                    )
                )

        with patch("asyncio.sleep", side_effect=fake_sleep):
            await service._poll_subscription(sub_data)

        assert sleep_calls >= 1
        callback.assert_called_once()
        _, visibility, wrapped = callback.call_args[0]
        assert visibility == SubscriptionVisibility.PRIVATE
        balances = sub_data.parse(wrapped)
        assert [(b.currency, b.available_balance) for b in balances] == [
            ("USD", Decimal("1500.25"))
        ]

    def test_ws_ticker_snapshot_mapper_parses_iso_timestamp_and_defaults_high_low(
            self,
    ) -> None:
        ws_frame = {
            "data": {
                "symbol": "BTC-USD",
                "subscription_id": "ticker-BTC-USD",
                "last_price": "119980.00",
                "bid": "119950.00",
                "ask": "120050.00",
                "mid": "120000.00",
            },
            "metadata": {
                "channel": "tickers",
                "type": "snapshot",
                "source_event_generated_at": "2026-07-29T12:23:53.911Z",
                "sent_at": "2026-07-29T12:23:53.916Z",
            },
        }
        market = RevolutXMarketDataMapper("BTC_USD").map(ws_frame)
        assert market is not None
        assert market.close_price == Decimal("119980.00")
        assert market.high_price == Decimal("119980.00")
        assert market.low_price == Decimal("119980.00")
        assert market.bid_price == Decimal("119950.00")
        assert market.ask_price == Decimal("120050.00")
        assert market.volume == Decimal("0")
        assert abs(market.timestamp - 1785327833.911) < 0.001

    def test_build_ws_auth_headers_produces_verifiable_signature(self) -> None:
        priv_key, pem = _generate_ed25519_keypair()
        service = self._build_service(api_key="revx-ws-key", pem=pem)

        headers = service._build_ws_auth_headers()
        assert headers is not None
        assert headers["X-Revx-API-Key"] == "revx-ws-key"
        ts = headers["X-Revx-Timestamp"]
        raw_sig = base64.b64decode(headers["X-Revx-Signature"])
        priv_key.public_key().verify(raw_sig, f"{ts}GET/api/ws/1.0".encode("utf-8"))

    async def test_ws_loop_subscribes_handles_ack_resync_error_and_snapshot(
            self,
    ) -> None:
        _, pem = _generate_ed25519_keypair()
        service = self._build_service(api_key="revx-ws-key", pem=pem)
        builder = service.builder().market_data("BTC_USD")
        sub_data = builder.get_subscription_data()
        service.subscribe(builder)

        callback = MagicMock()
        error_callback = MagicMock()
        service._callback = callback
        service.set_error_callback(error_callback)
        service._is_running = True

        frames = [
            json.dumps({
                "data": {"status": "accepted", "subscription_id": "ticker-BTC-USD"},
                "metadata": {"channel": "tickers", "type": "subscription_ack"},
            }),
            json.dumps({
                "data": {
                    "symbol": "BTC-USD",
                    "subscription_id": "ticker-BTC-USD",
                    "reason": "source_unavailable",
                },
                "metadata": {"channel": "tickers", "type": "resync"},
            }),
            json.dumps({
                "code": "server_busy",
                "message": "Try again later",
                "error_id": "err-1",
                "channel": "tickers",
            }),
            json.dumps({
                "data": {
                    "symbol": "BTC-USD",
                    "subscription_id": "ticker-BTC-USD",
                    "last_price": "120100.50",
                    "bid": "120090.00",
                    "ask": "120110.00",
                    "mid": "120100.00",
                },
                "metadata": {
                    "channel": "tickers",
                    "type": "snapshot",
                    "source_event_generated_at": "2026-07-29T12:23:53.911Z",
                },
            }),
        ]

        mock_ws = MagicMock()
        mock_ws.send = AsyncMock()
        mock_ws.close = AsyncMock()

        async def frame_iter():
            for item in frames:
                yield item
            service._is_running = False

        mock_ws.__aiter__ = MagicMock(side_effect=lambda: frame_iter())
        connect_cm = MagicMock()
        connect_cm.__aenter__ = AsyncMock(return_value=mock_ws)
        connect_cm.__aexit__ = AsyncMock(return_value=False)

        with patch(
                "src.exchange.clients.revolutx.revolutx_websocket_service.ws_client.connect",
                return_value=connect_cm,
        ) as mock_connect:
            await service._run_ws_loop()

        assert mock_connect.call_count == 1
        assert mock_ws.send.await_count == 1
        sent_sub = json.loads(mock_ws.send.await_args_list[0][0][0])
        assert sent_sub == {
            "action": "subscribe",
            "args": {
                "channel": "tickers",
                "symbols": "BTC-USD",
                "subscription_id": "ticker-BTC-USD",
            },
        }
        error_callback.assert_called_once_with("REVOLUT_X", "tickers", "server_busy")
        callback.assert_called_once()
        provider, visibility, wrapped = callback.call_args[0]
        assert provider == "REVOLUT_X"
        assert visibility == SubscriptionVisibility.PUBLIC
        assert sub_data.matches(wrapped) is True
        market = sub_data.parse(wrapped)
        assert market is not None
        assert market.close_price == Decimal("120100.50")

    async def test_ws_loop_handles_403_scope_error_and_resets_on_reload(self) -> None:
        _, pem = _generate_ed25519_keypair()
        service = self._build_service(api_key="revx-ws-key", pem=pem)
        service.subscribe(service.builder().market_data("BTC_USD"))
        error_callback = MagicMock()
        service.set_error_callback(error_callback)
        service._is_running = True

        resp = WsResponse(status_code=403, reason_phrase="Forbidden", headers=WsHeaders())
        connect_cm = MagicMock()
        connect_cm.__aenter__ = AsyncMock(side_effect=InvalidStatus(resp))
        connect_cm.__aexit__ = AsyncMock(return_value=False)

        async def stop_after_403(_seconds: float) -> None:
            service._is_running = False

        with patch(
                "src.exchange.clients.revolutx.revolutx_websocket_service.ws_client.connect",
                return_value=connect_cm,
        ), patch("asyncio.sleep", side_effect=stop_after_403):
            await service._run_ws_loop()

        assert service._ws_scope_rejected is True
        error_callback.assert_called_once_with("REVOLUT_X", "ws_connect", "HTTP403")

        service.reload_credentials(
            ResolvedExchangeCredentials(
                provider=ExchangeProvidersEnum.REVOLUT_X.value,
                api_key="new-scoped-key",
                secret_key=pem,
                source="database",
            )
        )
        assert service._ws_scope_rejected is False

    async def test_fallback_ticker_poll_skips_rest_when_ws_connected(self) -> None:
        service = self._build_service()
        sub_data = service.builder().market_data("BTC_USD").get_subscription_data()
        service._ws_connected = True
        service._is_running = True
        service._rest_service.execute_raw = MagicMock()

        async def stop_loop(_seconds: float) -> None:
            service._is_running = False

        with patch("asyncio.sleep", side_effect=stop_loop):
            await service._poll_subscription(sub_data)

        service._rest_service.execute_raw.assert_not_called()

    async def test_ticker_fallback_loop_batches_symbols_and_dispatches(self) -> None:
        service = self._build_service()
        btc_builder = service.builder().market_data("BTC_USD")
        eth_builder = service.builder().market_data("ETH_USD")
        sub_btc = btc_builder.get_subscription_data()
        sub_eth = eth_builder.get_subscription_data()
        service.subscribe(btc_builder)
        service.subscribe(eth_builder)

        callback = MagicMock()
        service._callback = callback
        service._is_running = True

        def fake_execute_raw(req_builder):
            assert req_builder.get_params()["symbols"] == "BTC-USD,ETH-USD"
            service._is_running = False
            return {
                "data": [
                    {
                        "symbol": "BTC-USD",
                        "last_price": "95000.00",
                        "bid": "94990.00",
                        "ask": "95010.00",
                        "high_24h": "96000.00",
                        "low_24h": "94000.00",
                        "volume_24h": "12.5",
                    },
                    {
                        "symbol": "ETH-USD",
                        "last_price": "3200.50",
                        "bid": "3200.00",
                        "ask": "3201.00",
                        "high_24h": "3250.00",
                        "low_24h": "3150.00",
                        "volume_24h": "80.0",
                    },
                ],
                "metadata": {"timestamp": 1700000000000},
            }

        service._rest_service.execute_raw = MagicMock(side_effect=fake_execute_raw)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            await service._run_ticker_fallback_loop()

        service._rest_service.execute_raw.assert_called_once()
        assert callback.call_count == 2
        btc_wrapped = callback.call_args_list[0][0][2]
        eth_wrapped = callback.call_args_list[1][0][2]
        assert sub_btc.matches(btc_wrapped) is True
        assert sub_eth.matches(eth_wrapped) is True
        assert sub_btc.parse(btc_wrapped).close_price == Decimal("95000.00")
        assert sub_eth.parse(eth_wrapped).close_price == Decimal("3200.50")

    async def test_ticker_fallback_loop_waits_grace_and_skips_when_ws_live(self) -> None:
        _, pem = _generate_ed25519_keypair()
        service = self._build_service(api_key="revx-ws-key", pem=pem)
        service.subscribe(service.builder().market_data("BTC_USD"))
        service._is_running = True
        service._rest_service.execute_raw = MagicMock()

        sleep_durations: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_durations.append(seconds)
            if seconds == service.WS_FALLBACK_GRACE_SEC:
                service._ws_connected = True
            else:
                service._is_running = False

        with patch("asyncio.sleep", side_effect=fake_sleep):
            await service._run_ticker_fallback_loop()

        assert service.WS_FALLBACK_GRACE_SEC in sleep_durations
        service._rest_service.execute_raw.assert_not_called()

    async def test_ticker_fallback_loop_applies_rate_limit_backoff(self) -> None:
        service = self._build_service()
        service.subscribe(service.builder().market_data("BTC_USD"))
        service._is_running = True
        service._rest_service.execute_raw = MagicMock(
            side_effect=RuntimeError('HTTP 429: {"message":"Rate limit exceeded"}')
        )
        error_callback = MagicMock()
        service.set_error_callback(error_callback)

        backoffs: list[float] = []

        async def record_sleep(seconds: float) -> None:
            backoffs.append(seconds)
            if len(backoffs) >= 2:
                service._is_running = False

        with patch("asyncio.sleep", side_effect=record_sleep):
            await service._run_ticker_fallback_loop()

        assert backoffs == [5.0, 10.0]
        assert error_callback.call_count == 2
        error_callback.assert_called_with("REVOLUT_X", "ticker_batch", "RuntimeError")

    def test_connect_subscribe_and_disconnect_clean_shutdown(self) -> None:
        service = self._build_service()
        service._rest_service.execute_raw = MagicMock(
            return_value={
                "data": [
                    {"symbol": "BTC-USD", "last_price": "95000.00"},
                    {"symbol": "ETH-USD", "last_price": "3200.00"},
                ],
                "metadata": {"timestamp": 1700000000000},
            }
        )
        updates: list[dict] = []
        thread_exceptions: list[threading.ExceptHookArgs] = []
        original_hook = threading.excepthook

        def capture_excepthook(args: threading.ExceptHookArgs) -> None:
            thread_exceptions.append(args)

        threading.excepthook = capture_excepthook
        try:
            service.connect(lambda _p, _v, msg: updates.append(msg))
            thread_ref = service._thread
            assert thread_ref is not None
            service.subscribe(service.builder().market_data("BTC_USD"))
            service.subscribe(service.builder().market_data("ETH_USD"))
            service.disconnect()
            assert thread_ref.is_alive() is False
        finally:
            threading.excepthook = original_hook

        assert thread_exceptions == []
        assert service._loop is None
        assert service._shutdown_event is None

    def test_unsubscribe_cancels_task_via_call_soon_threadsafe(self) -> None:
        service = self._build_service()
        builder = service.builder().account_balance()
        sub_data = builder.get_subscription_data()
        sub_id = builder.key
        assert sub_id is not None

        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        mock_task = MagicMock()
        service._loop = mock_loop
        service._subscriptions[sub_id] = sub_data
        service._tasks[sub_id] = mock_task

        service.unsubscribe(builder)

        mock_loop.call_soon_threadsafe.assert_called_once_with(mock_task.cancel)
        mock_task.cancel.assert_not_called()
        assert sub_id not in service._tasks
        assert sub_id not in service._subscriptions
