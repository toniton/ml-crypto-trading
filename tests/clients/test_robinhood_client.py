from __future__ import annotations

import base64
from decimal import Decimal
import json
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
import pytest

import src.exchange.clients
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.exchange_rest_service import ExchangeRestService
from src.core.interfaces.exchange_websocket_service import ExchangeWebSocketService
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.robinhood import (
    RobinhoodRestService,
    RobinhoodWebSocketService,
)
from src.exchange.clients.robinhood.robinhood_candles import RobinhoodCandleProvider
from src.exchange.clients.robinhood.robinhood_mappers import (
    RobinhoodAccountBalanceMapper,
    RobinhoodInstrumentMetadataMapper,
    RobinhoodMarketDataMapper,
    RobinhoodOrderMapper,
    RobinhoodOrdersMapper,
)
from src.exchange.clients.robinhood.robinhood_rest_builder import RobinhoodRestBuilder
from src.exchange.clients.robinhood.robinhood_signer import (
    RobinhoodSigner,
    RobinhoodSigningPayload,
)
from src.exchange.clients.robinhood.robinhood_symbol import RobinhoodSymbol
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.configuration.helpers.application_helper import ApplicationHelper
from src.trading.helpers.request_helper import ExchangeRequestError


def _generate_ed25519_keypair() -> tuple[Ed25519PrivateKey, str, str]:
    private_key = Ed25519PrivateKey.generate()
    raw_seed = private_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    seed_b64 = base64.b64encode(raw_seed).decode("ascii")
    return private_key, seed_b64, pem


class TestRobinhoodSymbol:
    def test_symbol_conversions(self) -> None:
        assert RobinhoodSymbol.to_api_symbol("BTC_USD") == "BTC-USD"
        assert RobinhoodSymbol.to_api_symbol("eth/usd") == "ETH-USD"
        assert RobinhoodSymbol.to_canonical_symbol("BTC-USD") == "BTC_USD"
        assert RobinhoodSymbol.to_canonical_symbol("sol/usd") == "SOL_USD"
        assert RobinhoodSymbol.to_ccxt_symbol("BTC_USD") == "BTC/USD"
        assert RobinhoodSymbol.to_ccxt_symbol("ETH-USD") == "ETH/USD"
        assert RobinhoodSymbol.extract_asset_code("BTC-USD") == "BTC"


class TestRobinhoodSigner:
    def test_sign_headers_with_base64_seed_matches_canonical_message(self) -> None:
        private_key, seed_b64, _ = _generate_ed25519_keypair()
        body = json.dumps({"symbol": "BTC-USD", "side": "buy"}, separators=(",", ":"))
        payload = RobinhoodSigningPayload(
            method="post",
            request_path="/api/v1/crypto/trading/orders/",
            body=body,
            timestamp_sec=1700000000,
        )

        headers = RobinhoodSigner.sign_headers("rh-api-123", seed_b64, payload)

        assert headers["x-api-key"] == "rh-api-123"
        assert headers["x-timestamp"] == "1700000000"
        assert headers["Content-Type"] == "application/json; charset=utf-8"
        expected_message = (
            f"rh-api-1231700000000/api/v1/crypto/trading/orders/POST{body}"
        ).encode("utf-8")
        private_key.public_key().verify(
            base64.b64decode(headers["x-signature"]),
            expected_message,
        )

    def test_sign_headers_with_64_byte_keypair_and_pem(self) -> None:
        private_key, seed_b64, pem = _generate_ed25519_keypair()
        raw_seed = base64.b64decode(seed_b64)
        raw_pub = private_key.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
        keypair_b64 = base64.b64encode(raw_seed + raw_pub).decode("ascii")
        payload = RobinhoodSigningPayload(
            method="GET",
            request_path="/api/v1/crypto/trading/accounts/",
            timestamp_sec=1700000100,
        )

        sig_pem = RobinhoodSigner.sign_headers("k", pem, payload)["x-signature"]
        sig_keypair = RobinhoodSigner.sign_headers("k", keypair_b64, payload)[
            "x-signature"
        ]
        assert sig_pem == sig_keypair

    def test_load_ed25519_key_rejects_invalid_and_rsa_keys(self) -> None:
        with pytest.raises(ValueError, match="cannot be empty"):
            RobinhoodSigner.load_ed25519_key("   ")

        with pytest.raises(ValueError, match="Invalid Ed25519"):
            RobinhoodSigner.load_ed25519_key("not-valid-base64!!!")

        short_b64 = base64.b64encode(b"short").decode("ascii")
        with pytest.raises(ValueError, match="Expected 32 bytes"):
            RobinhoodSigner.load_ed25519_key(short_b64)

        rsa_pem = generate_private_key(
            public_exponent=65537, key_size=2048
        ).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("utf-8")
        with pytest.raises(ValueError, match="must be an Ed25519 key"):
            RobinhoodSigner.load_ed25519_key(rsa_pem)


class TestRobinhoodMappers:
    def test_market_data_mapper_computes_mid_and_spreads(self) -> None:
        mapper = RobinhoodMarketDataMapper("BTC_USD")
        payload = {
            "results": [
                {
                    "symbol": "ETH-USD",
                    "bid_inclusive_of_sell_spread": "2990",
                    "ask_inclusive_of_buy_spread": "3010",
                },
                {
                    "symbol": "BTC-USD",
                    "bid_inclusive_of_sell_spread": "99000",
                    "ask_inclusive_of_buy_spread": "101000",
                    "timestamp": "2026-01-01T12:00:00Z",
                },
            ]
        }

        mapped = mapper.map(payload)
        assert mapped is not None
        assert mapped.close_price == Decimal("100000")
        assert mapped.bid_price == Decimal("99000")
        assert mapped.ask_price == Decimal("101000")
        assert mapped.high_price == Decimal("101000")
        assert mapped.low_price == Decimal("99000")
        assert mapped.timestamp > 0

    def test_account_balance_mapper_merges_accounts_and_holdings(self) -> None:
        payload = {
            "accounts": [
                {"buying_power": "2500.50", "buying_power_currency": "USD"},
                {"buying_power": "0.00", "buying_power_currency": "USD"},
            ],
            "holdings": [
                {"asset_code": "BTC", "quantity_available_for_trading": "0.25"},
                {"asset_code": "ETH", "total_quantity": "1.5"},
                {"asset_code": "DOGE", "quantity_available_for_trading": "0"},
            ],
        }
        balances = {
            b.currency: b.available_balance
            for b in RobinhoodAccountBalanceMapper().map(payload)
        }
        assert balances == {
            "USD": Decimal("2500.50"),
            "BTC": Decimal("0.25"),
            "ETH": Decimal("1.5"),
        }

    def test_order_mapper_handles_limit_filled_and_executions(self) -> None:
        payload = {
            "id": "rh-venue-id-1",
            "client_order_id": "cli-uuid-1",
            "symbol": "BTC-USD",
            "side": "buy",
            "state": "filled",
            "created_at": "2026-01-01T10:00:00-04:00",
            "updated_at": "2026-01-01T10:01:00-04:00",
            "limit_order_config": {"asset_quantity": "0.1", "limit_price": "95000"},
            "executions": [
                {"quantity": "0.04", "effective_price": "94000", "fee": "1.0"},
                {"quantity": "0.06", "effective_price": "95000", "fee": "1.5"},
            ],
        }
        order = RobinhoodOrderMapper().map(payload)
        assert order is not None
        assert order.uuid == "cli-uuid-1"
        assert order.provider_name == ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value
        assert order.ticker_symbol == "BTC_USD"
        assert order.trade_action == TradeAction.BUY
        assert order.status == OrderStatus.COMPLETED
        assert order.quantity == "0.1"
        assert order.price == Decimal("95000")
        assert order.fill_price == Decimal("94600")
        assert order.fees == Decimal("2.5")
        assert order.executed_time is not None

    def test_orders_mapper_status_variants(self) -> None:
        payload = {
            "results": [
                {"id": "1", "symbol": "BTC-USD", "side": "sell", "state": "open"},
                {"id": "2", "symbol": "BTC-USD", "side": "buy", "state": "canceled"},
                {
                    "id": "3",
                    "symbol": "BTC-USD",
                    "side": "buy",
                    "state": "partially_filled",
                },
                {"id": "4", "symbol": "BTC-USD", "side": "buy", "state": "rejected"},
            ]
        }
        orders = RobinhoodOrdersMapper().map(payload)
        assert [o.status for o in orders] == [
            OrderStatus.PENDING,
            OrderStatus.CANCELLED,
            OrderStatus.PROCESSING,
            OrderStatus.REJECTED,
        ]

    def test_instrument_metadata_mapper_filters_non_tradable(self) -> None:
        mapper = RobinhoodInstrumentMetadataMapper("BTC_USD")
        payload = {
            "results": [
                {
                    "symbol": "BTC-USD",
                    "status": "tradable",
                    "min_order_size": "0.0001",
                    "asset_increment": "0.000001",
                    "quote_increment": "0.01",
                }
            ]
        }
        meta = mapper.map(payload)
        assert meta is not None
        assert meta.symbol == "BTC_USD"
        assert meta.min_quantity == Decimal("0.0001")
        assert meta.quantity_step == Decimal("0.000001")
        assert meta.quantity_precision == 6
        assert meta.price_precision == 2

        halted = {
            "results": [
                {"symbol": "BTC-USD", "status": "halt", "min_order_size": "0.0001"}
            ]
        }
        assert mapper.map(halted) is None


class TestRobinhoodCandleProvider:
    def test_record_quote_and_merge_reference_candles(self) -> None:
        provider = RobinhoodCandleProvider(source_exchange="coinbase")
        fake_client = MagicMock()
        fake_client.fetch_ohlcv.return_value = [
            [1700000040 * 1000, 100, 105, 99, 102, 12],
            [1700000100 * 1000, 102, 104, 101, 103, 8],
        ]
        provider._ccxt_client = fake_client  # pylint: disable=protected-access
        provider.register_series("BTC_USD", Timeframe.MIN1)
        provider.record_quote("BTC-USD", Decimal("104"), 1700000105.0)
        provider.record_quote("BTC-USD", Decimal("110"), 1700000110.0)
        provider.record_quote("BTC-USD", Decimal("106"), 1700000115.0)

        candles = provider.get_candles("BTC_USD", Timeframe.MIN1, limit=5)
        assert len(candles) == 2
        assert candles[0].close == Decimal("102")
        assert candles[1].open == Decimal("104")
        assert candles[1].high == Decimal("110")
        assert candles[1].low == Decimal("104")
        assert candles[1].close == Decimal("106")

    def test_reference_fetch_failure_degrades_gracefully(self) -> None:
        provider = RobinhoodCandleProvider(source_exchange="coinbase")
        fake_client = MagicMock()
        fake_client.fetch_ohlcv.side_effect = RuntimeError("network down")
        provider._ccxt_client = fake_client  # pylint: disable=protected-access
        provider.register_series("ETH_USD", Timeframe.MIN5)
        provider.record_quote("ETH_USD", Decimal("3000"), 1700000100.0)

        candles = provider.get_candles("ETH_USD", Timeframe.MIN5)
        assert len(candles) == 1
        assert candles[0].close == Decimal("3000")

    def test_disabled_source_exchange_skips_ccxt(self) -> None:
        provider = RobinhoodCandleProvider(source_exchange="none")
        assert provider.source_exchange is None
        assert provider.get_candles("BTC_USD", Timeframe.MIN1) == []


class TestRobinhoodRestService:
    @staticmethod
    def _build_service(
            api_version: str = "v1",
            extra_config: dict | None = None,
    ) -> RobinhoodRestService:
        _, seed_b64, _ = _generate_ed25519_keypair()
        service = RobinhoodRestService(
            candle_provider=RobinhoodCandleProvider(source_exchange="none")
        )
        cfg = {"api_version": api_version, **(extra_config or {})}
        service.reload_credentials(
            ResolvedExchangeCredentials(
                provider=ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value,
                api_key="rh-test-key",
                secret_key=seed_b64,
                extra_config=cfg,
                source="database",
            )
        )
        return service

    def test_account_balance_fetches_accounts_and_paginated_holdings(self) -> None:
        service = self._build_service()
        responses = [
            {
                "account_number": "12345",
                "buying_power": "1000.00",
                "buying_power_currency": "USD",
            },
            {
                "results": [
                    {"asset_code": "BTC", "quantity_available_for_trading": "0.1"}
                ],
                "next": (
                    "https://trading.robinhood.com/api/v1/crypto/trading/holdings/"
                    "?cursor=page2"
                ),
            },
            {
                "results": [
                    {"asset_code": "ETH", "quantity_available_for_trading": "2.0"}
                ],
                "next": None,
            },
        ]
        with patch(
                "src.exchange.clients.robinhood.robinhood_rest_service."
                "RequestHelper.execute_request",
                side_effect=responses,
        ) as mock_exec:
            balances = service.execute(service.builder().account_balance())
            assert mock_exec.call_count == 3
            bal_map = {b.currency: b.available_balance for b in balances}
            assert bal_map == {
                "USD": Decimal("1000.00"),
                "BTC": Decimal("0.1"),
                "ETH": Decimal("2.0"),
            }

    def test_create_get_and_cancel_order_uses_venue_id_and_post_cancel(self) -> None:
        service = self._build_service()
        with patch(
                "src.exchange.clients.robinhood.robinhood_rest_service."
                "RequestHelper.execute_request",
        ) as mock_exec:
            mock_exec.return_value = {
                "id": "venue-order-99",
                "client_order_id": "client-order-1",
                "symbol": "BTC-USD",
                "side": "buy",
                "state": "open",
            }
            create_builder = service.builder().create_order(
                "client-order-1",
                "BTC_USD",
                "0.01",
                Decimal("90000"),
                TradeAction.BUY,
            )
            service.execute(create_builder)
            create_req = mock_exec.call_args[0][0]
            assert create_req.get_method() == "POST"
            body = json.loads(create_req.data.decode("utf-8"))
            assert body["type"] == "limit"
            assert body["limit_order_config"] == {
                "asset_quantity": "0.01",
                "limit_price": "90000",
                "time_in_force": "gtc",
            }

            service.execute(service.builder().cancel_order("client-order-1"))
            cancel_req = mock_exec.call_args[0][0]
            assert cancel_req.get_method() == "POST"
            assert cancel_req.full_url.endswith(
                "/api/v1/crypto/trading/orders/venue-order-99/cancel/"
            )

    def test_v2_auto_discovers_account_number_for_order_placement(self) -> None:
        service = self._build_service(api_version="v2")
        with patch(
                "src.exchange.clients.robinhood.robinhood_rest_service."
                "RequestHelper.execute_request",
                side_effect=[
                    {"results": [{"account_number": "RH-V2-777"}]},
                    {"id": "v2-ord-1", "client_order_id": "cli-v2"},
                ],
        ) as mock_exec:
            service.execute(
                service.builder().create_order(
                    "cli-v2",
                    "BTC_USD",
                    "0.02",
                    Decimal("95000"),
                    TradeAction.BUY,
                    metadata={"order_type": "market"},
                )
            )
            post_req = mock_exec.call_args_list[1][0][0]
            assert "/api/v2/crypto/trading/orders/" in post_req.full_url
            assert "account_number=RH-V2-777" in post_req.full_url
            body = json.loads(post_req.data.decode("utf-8"))
            assert body["type"] == "market"
            assert body["market_order_config"] == {"asset_quantity": "0.02"}

    def test_rate_limit_429_retries_then_succeeds(self) -> None:
        service = self._build_service()
        err_429 = ExchangeRequestError("rate limited", http_status=429)
        with (
                patch(
                    "src.exchange.clients.robinhood.robinhood_rest_service."
                    "RequestHelper.execute_request",
                    side_effect=[err_429, {"results": []}],
                ) as mock_exec,
                patch(
                    "src.exchange.clients.robinhood.robinhood_rest_service.time.sleep"
                ) as mock_sleep,
        ):
            service.execute(service.builder().get_open_orders())
            assert mock_exec.call_count == 2
            mock_sleep.assert_called_once()

    def test_metadata_cache_and_fee_overrides(self) -> None:
        service = self._build_service(
            extra_config={"maker_fee_pct": "0.10", "taker_fee_pct": "0.25"}
        )
        fees = service.execute(service.builder().account_fees())
        assert fees.maker_fee_pct == Decimal("0.10")
        assert fees.taker_fee_pct == Decimal("0.25")

        pairs_payload = {
            "results": [
                {
                    "symbol": "BTC-USD",
                    "status": "tradable",
                    "min_order_size": "0.0001",
                    "asset_increment": "0.000001",
                    "quote_increment": "0.01",
                }
            ]
        }
        with patch(
                "src.exchange.clients.robinhood.robinhood_rest_service."
                "RequestHelper.execute_request",
                return_value=pairs_payload,
        ) as mock_exec:
            first = service.execute(service.builder().instrument_metadata("BTC_USD"))
            second = service.execute(service.builder().instrument_metadata("BTC_USD"))
            assert first is not None and second is not None
            assert mock_exec.call_count == 1

    def test_builder_batch_market_data_preserves_repeated_symbol_params(self) -> None:
        builder = RobinhoodRestBuilder().batch_market_data(["ETH_USD", "BTC_USD"])
        req = builder.build_request("https://trading.robinhood.com")
        assert req.full_url.endswith(
            "/api/v1/crypto/marketdata/best_bid_ask/?symbol=BTC-USD&symbol=ETH-USD"
        )


class TestRobinhoodWebSocketService:
    def test_emits_batched_tickers_and_deduplicates_orders(self) -> None:
        rest_service = MagicMock(spec=RobinhoodRestService)
        rest_service.candle_provider = RobinhoodCandleProvider(source_exchange="none")
        rest_service.has_private_credentials.return_value = True
        ws_service = RobinhoodWebSocketService(rest_service=rest_service)

        received: list[tuple[str, SubscriptionVisibility, dict]] = []
        ws_service._callback = lambda ex, vis, data: received.append((ex, vis, data))  # pylint: disable=protected-access
        ws_service.subscribe(ws_service.builder().market_data("BTC_USD"))
        ws_service.subscribe(ws_service.builder().market_data("ETH_USD"))

        ws_service._emit_batched_tickers(  # pylint: disable=protected-access
            ["BTC_USD", "ETH_USD"],
            {
                "results": [
                    {"symbol": "BTC-USD", "bid_inclusive_of_sell_spread": "100"},
                    {"symbol": "ETH-USD", "bid_inclusive_of_sell_spread": "50"},
                ]
            },
        )
        assert len(received) == 2
        assert {item[2]["symbol"] for item in received} == {"BTC_USD", "ETH_USD"}

        payload = {
            "results": [
                {
                    "id": "ord-1",
                    "client_order_id": "cli-1",
                    "state": "open",
                    "filled_asset_quantity": "0",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ]
        }
        assert len(ws_service._collect_changed_orders(payload)) == 1  # pylint: disable=protected-access
        assert len(ws_service._collect_changed_orders(payload)) == 0  # pylint: disable=protected-access

    def test_auto_discovery_registers_robinhood_services(self) -> None:
        ApplicationHelper.import_modules(src.exchange.clients)
        assert RobinhoodRestService in ExchangeRestService.__subclasses__()
        assert RobinhoodWebSocketService in ExchangeWebSocketService.__subclasses__()
