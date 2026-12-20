from __future__ import annotations

from decimal import Decimal
import threading
import time
from typing import Any, ClassVar, Optional
from urllib.parse import parse_qsl, urlparse

from api.interfaces.fees import Fees
from src.configuration.environment_config import (
    EnvironmentConfig,
    RobinhoodCredentials,
)
from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.robinhood.robinhood_candles import RobinhoodCandleProvider
from src.exchange.clients.robinhood.robinhood_mappers import (
    RobinhoodBaseMapper,
    RobinhoodMarketDataMapper,
)
from src.exchange.clients.robinhood.robinhood_rest_builder import (
    RobinhoodEndpoint,
    RobinhoodRestBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.helpers.request_helper import ExchangeRequestError, RequestHelper


class RobinhoodRestService(ExchangeRestService, ApplicationLoggingMixin):
    """Native REST service for the official Robinhood Crypto Trading API."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value,
    }
    DEFAULT_REST_ENDPOINT: ClassVar[str] = "https://trading.robinhood.com"
    DEFAULT_API_VERSION: ClassVar[str] = "v1"
    METADATA_CACHE_TTL_SEC: ClassVar[float] = 300.0
    MAX_PAGINATION_PAGES: ClassVar[int] = 20
    MAX_RATE_LIMIT_RETRIES: ClassVar[int] = 3
    INITIAL_RETRY_BACKOFF_SEC: ClassVar[float] = 0.5

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            candle_provider: Optional[RobinhoodCandleProvider] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value
        )
        self._credential_manager = credential_manager
        self._lock = threading.RLock()
        self._base_url = self.DEFAULT_REST_ENDPOINT
        self._api_key: Optional[str] = None
        self._secret_key: Optional[str] = None
        self._extra_config: dict[str, Any] = {}
        self._api_version = self.DEFAULT_API_VERSION
        self._cached_account_number: Optional[str] = None
        self._client_to_venue_order_id: dict[str, str] = {}
        self._pairs_cache: Optional[tuple[str, float, dict[str, Any]]] = None
        self._candle_provider = candle_provider or RobinhoodCandleProvider()
        self._load_initial_config()

    @property
    def candle_provider(self) -> RobinhoodCandleProvider:
        """Return candle provider managing synthetic aggregation and OHLCV backfill."""
        return self._candle_provider

    def _load_initial_config(self) -> None:
        exchanges_cfg = ExchangesConfig()
        if exchanges_cfg.robinhood_crypto.rest_endpoint:
            self._base_url = exchanges_cfg.robinhood_crypto.rest_endpoint.rstrip("/")

        if self._credential_manager is not None:
            resolved = self._credential_manager.resolve_credentials(
                ExchangeProvidersEnum.ROBINHOOD_CRYPTO
            )
            self._apply_resolved(resolved)
            return

        creds = self._load_env_credentials(exchanges_cfg.robinhood_crypto)
        if creds is None:
            return
        self._api_key = creds.api_key.strip() if creds.api_key else None
        try:
            self._secret_key = creds.resolve_secret_key()
        except OSError as exc:
            self.app_logger.warning(
                "Unable to read Robinhood Crypto secret key file: %s", exc
            )
        extra: dict[str, Any] = {}
        if creds.api_version:
            extra["api_version"] = creds.api_version.strip().lower()
        if creds.account_number:
            extra["account_number"] = creds.account_number.strip()
        if creds.candle_source_exchange is not None:
            extra["candle_source_exchange"] = creds.candle_source_exchange.strip()
        self._apply_extra_config(extra)

    def _load_env_credentials(
            self, yaml_fallback: RobinhoodCredentials
    ) -> Optional[RobinhoodCredentials]:
        try:
            env_cfg = EnvironmentConfig()
            if env_cfg.robinhood_crypto is not None:
                return env_cfg.robinhood_crypto
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "EnvironmentConfig unavailable for Robinhood Crypto fallback: %s",
                exc,
            )
        return yaml_fallback

    def _apply_extra_config(self, extra_config: dict[str, Any]) -> None:
        self._extra_config = dict(extra_config or {})
        raw_version = str(
            self._extra_config.get("api_version") or self.DEFAULT_API_VERSION
        ).strip().lower()
        self._api_version = raw_version if raw_version in ("v1", "v2") else "v1"
        raw_account = self._extra_config.get("account_number")
        self._cached_account_number = str(raw_account).strip() if raw_account else None
        if "candle_source_exchange" in self._extra_config:
            self._candle_provider.set_source_exchange(
                self._extra_config["candle_source_exchange"]
            )
        self._pairs_cache = None

    def _apply_resolved(self, credentials: ResolvedExchangeCredentials) -> None:
        self._api_key = credentials.api_key
        self._secret_key = credentials.secret_key
        self._apply_extra_config(dict(credentials.extra_config or {}))

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider

    def has_private_credentials(self) -> bool:
        """Return True when both API key and Ed25519 secret key are configured."""
        with self._lock:
            return bool(self._api_key and self._secret_key)

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh Robinhood Crypto credentials and runtime options."""
        with self._lock:
            self._apply_resolved(credentials)

    def builder(self) -> RobinhoodRestBuilder:
        with self._lock:
            api_version = self._api_version
        return RobinhoodRestBuilder(api_version=api_version)

    def execute(self, builder: RobinhoodRestBuilder) -> R:
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, RobinhoodEndpoint):
            raise ValueError("Invalid builder type for RobinhoodRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees()
        if endpoint.local_op == "candles":
            return self._execute_candles(builder)

        raw_response = self.execute_raw(builder)
        mapper = builder.mapper()
        return mapper.map(raw_response) if mapper else raw_response

    def execute_raw(self, builder: RobinhoodRestBuilder) -> Any:
        """Execute a Robinhood Crypto REST builder and return parsed JSON payload."""
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, RobinhoodEndpoint):
            raise ValueError("Invalid builder type for RobinhoodRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees()
        if endpoint.local_op == "candles":
            return self._execute_candles(builder)

        with self._lock:
            base_url = self._base_url
            api_version = self._api_version

        if endpoint.local_op == "account_balance":
            return self._fetch_combined_balances(base_url, api_version)

        if endpoint.local_op == "instrument_metadata":
            return self._fetch_pairs_cached(builder, base_url, api_version)

        if endpoint.local_op in ("get_order", "cancel_order"):
            client_id = builder.pop_client_order_id_lookup()
            if client_id:
                venue_id = self._resolve_venue_order_id(client_id, base_url, api_version)
                builder.replace_path_order_id(venue_id)

        if api_version == "v2" and endpoint.local_op in (
                "create_order",
                "get_open_orders",
                "get_orders",
                "get_order",
                "cancel_order",
        ):
            account_number = self._resolve_account_number(base_url)
            if account_number:
                builder.set_account_number(account_number)

        response = self._send_signed_request(builder, base_url)
        if endpoint.local_op in ("market_data", "batch_market_data"):
            self._record_quote_observations(response)
        elif endpoint.local_op in (
                "create_order",
                "get_open_orders",
                "get_orders",
                "get_order",
        ):
            self._record_order_mappings(response, builder.get_body())
        return response

    def _compute_fees(self) -> Fees:
        with self._lock:
            extra = dict(self._extra_config)
        raw_maker = extra.get("maker_fee_pct")
        raw_taker = extra.get("taker_fee_pct")
        maker_pct = (
            Decimal(str(raw_maker))
            if raw_maker is not None
            else RobinhoodBaseMapper.DEFAULT_MAKER_FEE_PCT
        )
        taker_pct = (
            Decimal(str(raw_taker))
            if raw_taker is not None
            else RobinhoodBaseMapper.DEFAULT_TAKER_FEE_PCT
        )
        return Fees(maker_fee_pct=maker_pct, taker_fee_pct=taker_pct)

    def _execute_candles(self, builder: RobinhoodRestBuilder) -> list[Any]:
        candle_req = builder.get_candle_request()
        if not candle_req:
            return []
        return self._candle_provider.get_candles(
            ticker_symbol=candle_req["ticker_symbol"],
            timeframe=candle_req["timeframe"],
            start_time=candle_req.get("start_time"),
            end_time=candle_req.get("end_time"),
            limit=candle_req.get("limit"),
        )

    def _fetch_combined_balances(
            self, base_url: str, api_version: str
    ) -> dict[str, list[dict[str, Any]]]:
        accounts_builder = RobinhoodRestBuilder(api_version=api_version).accounts()
        accounts_payload = self._send_signed_request(accounts_builder, base_url)
        accounts = self._extract_accounts(accounts_payload)
        self._cache_account_number_from_accounts(accounts)

        holdings_builder = RobinhoodRestBuilder(api_version=api_version).holdings()
        holdings = self._fetch_paginated_results(holdings_builder, base_url)
        return {"accounts": accounts, "holdings": holdings}

    @staticmethod
    def _extract_accounts(payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            results = payload.get("results")
            if isinstance(results, list):
                return [item for item in results if isinstance(item, dict)]
            if "buying_power" in payload or "account_number" in payload:
                return [payload]
        return []

    def _cache_account_number_from_accounts(
            self, accounts: list[dict[str, Any]]
    ) -> None:
        for account in accounts:
            account_number = account.get("account_number")
            if account_number:
                with self._lock:
                    self._cached_account_number = str(account_number).strip()
                return

    def _resolve_account_number(self, base_url: str) -> Optional[str]:
        with self._lock:
            cached = self._cached_account_number
        if cached:
            return cached
        accounts_builder = RobinhoodRestBuilder(api_version="v2").accounts()
        payload = self._send_signed_request(accounts_builder, base_url)
        accounts = self._extract_accounts(payload)
        self._cache_account_number_from_accounts(accounts)
        with self._lock:
            return self._cached_account_number

    def _fetch_pairs_cached(
            self, builder: RobinhoodRestBuilder, base_url: str, api_version: str
    ) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if self._pairs_cache is not None:
                cached_ver, cached_at, cached_payload = self._pairs_cache
                if (
                        cached_ver == api_version
                        and (now - cached_at) < self.METADATA_CACHE_TTL_SEC
                ):
                    return cached_payload

        results = self._fetch_paginated_results(builder, base_url)
        combined = {"results": results}
        with self._lock:
            self._pairs_cache = (api_version, time.monotonic(), combined)
        return combined

    def _fetch_paginated_results(
            self, initial_builder: RobinhoodRestBuilder, base_url: str
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        current_builder: Optional[RobinhoodRestBuilder] = initial_builder
        seen_next_urls: set[str] = set()

        for _ in range(self.MAX_PAGINATION_PAGES):
            if current_builder is None:
                break
            payload = self._send_signed_request(current_builder, base_url)
            if isinstance(payload, list):
                collected.extend(item for item in payload if isinstance(item, dict))
                break
            if not isinstance(payload, dict):
                break
            results = payload.get("results")
            if isinstance(results, list):
                collected.extend(item for item in results if isinstance(item, dict))
            next_url = payload.get("next")
            if not next_url or not isinstance(next_url, str):
                break
            if next_url in seen_next_urls:
                break
            seen_next_urls.add(next_url)
            parsed = urlparse(next_url)
            next_path = parsed.path
            next_pairs = parse_qsl(parsed.query, keep_blank_values=False)
            current_builder = RobinhoodRestBuilder(
                api_version=initial_builder.api_version
            ).raw_path_get(next_path, next_pairs)

        return collected

    def _send_signed_request(
            self, builder: RobinhoodRestBuilder, base_url: str
    ) -> Any:
        endpoint = builder.get_endpoint()
        assert endpoint is not None

        for attempt in range(self.MAX_RATE_LIMIT_RETRIES + 1):
            if endpoint.private:
                with self._lock:
                    api_key = self._api_key
                    secret_key = self._secret_key
                if not api_key or not secret_key:
                    raise ValueError("Robinhood Crypto credentials are not configured.")
                builder.sign(api_key, secret_key, base_url)
            request = builder.build_request(base_url)
            try:
                return RequestHelper.execute_request(request)
            except ExchangeRequestError as exc:
                if exc.http_status != 429 or attempt >= self.MAX_RATE_LIMIT_RETRIES:
                    raise
                delay = self.INITIAL_RETRY_BACKOFF_SEC * (2 ** attempt)
                self.app_logger.warning(
                    "Robinhood Crypto rate limited (HTTP 429); retrying in %.2fs",
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError("Robinhood Crypto request retry loop exhausted.")

    def _record_quote_observations(self, response: Any) -> None:
        if not isinstance(response, dict):
            return
        results = response.get("results")
        items = results if isinstance(results, list) else []
        mapper = RobinhoodMarketDataMapper()
        for entry in items:
            if not isinstance(entry, dict) or not entry.get("symbol"):
                continue
            mapped = mapper.map(entry)
            if mapped is not None:
                self._candle_provider.record_quote(
                    str(entry["symbol"]), mapped.close_price, mapped.timestamp
                )

    def _record_order_mappings(
            self, response: Any, request_body: Optional[dict[str, Any]] = None
    ) -> None:
        if not isinstance(response, dict):
            return
        results = response.get("results")
        items = results if isinstance(results, list) else [response]
        req_client_id = (
            request_body.get("client_order_id")
            if isinstance(request_body, dict)
            else None
        )
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                venue_id = item.get("id")
                client_id = item.get("client_order_id") or req_client_id
                if client_id and venue_id:
                    self._client_to_venue_order_id[str(client_id)] = str(venue_id)

    def _resolve_venue_order_id(
            self, order_id: str, base_url: str, api_version: str
    ) -> str:
        with self._lock:
            cached = self._client_to_venue_order_id.get(order_id)
        if cached:
            return cached

        lookup_builder = RobinhoodRestBuilder(api_version=api_version).get_orders(
            limit=100
        )
        if api_version == "v2":
            account_number = self._resolve_account_number(base_url)
            if account_number:
                lookup_builder.set_account_number(account_number)
        try:
            items = self._fetch_paginated_results(lookup_builder, base_url)
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "Venue order lookup failed on %s: %s", self._provider, exc
            )
            return order_id

        self._record_order_mappings({"results": items})
        with self._lock:
            return self._client_to_venue_order_id.get(order_id, order_id)
