from __future__ import annotations

from decimal import Decimal
import threading
import time
from typing import Any, ClassVar, Optional

from api.interfaces.fees import Fees
from src.configuration.environment_config import (
    EnvironmentConfig,
    RevolutXCredentials,
)
from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.revolutx.revolutx_mappers import RevolutXBaseMapper
from src.exchange.clients.revolutx.revolutx_rest_builder import (
    RevolutXEndpoint,
    RevolutXRestBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.helpers.request_helper import RequestHelper


class RevolutXRestService(ExchangeRestService, ApplicationLoggingMixin):
    """Native REST service for the Revolut X Crypto Exchange API."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.REVOLUT_X.value,
    }
    DEFAULT_REST_ENDPOINT: ClassVar[str] = "https://revx.revolut.com/api"
    MAX_CANDLE_WINDOW_MS: ClassVar[int] = 7 * 24 * 60 * 60 * 1000
    THIRTY_DAYS_MS: ClassVar[int] = 30 * 24 * 60 * 60 * 1000
    METADATA_CACHE_TTL_SEC: ClassVar[float] = 300.0

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.REVOLUT_X.value
        )
        self._credential_manager = credential_manager
        self._lock = threading.RLock()
        self._base_url = self.DEFAULT_REST_ENDPOINT
        self._api_key: Optional[str] = None
        self._secret_key: Optional[str] = None
        self._extra_config: dict[str, Any] = {}
        self._client_to_venue_order_id: dict[str, str] = {}
        self._pairs_cache: Optional[tuple[str, float, dict[str, Any]]] = None
        self._load_initial_config()

    def _load_initial_config(self) -> None:
        exchanges_cfg = ExchangesConfig()
        if exchanges_cfg.revolut_x.rest_endpoint:
            self._base_url = exchanges_cfg.revolut_x.rest_endpoint.rstrip("/")

        if self._credential_manager is not None:
            resolved = self._credential_manager.resolve_credentials(
                ExchangeProvidersEnum.REVOLUT_X
            )
            self._apply_resolved(resolved)
            return

        creds = self._load_env_credentials(exchanges_cfg.revolut_x)
        if creds is None:
            return
        self._api_key = creds.api_key.strip() if creds.api_key else None
        try:
            self._secret_key = creds.resolve_secret_key()
        except OSError as exc:
            self.app_logger.warning(
                "Unable to read Revolut X secret key file: %s", exc
            )
        if creds.region:
            self._extra_config["region"] = creds.region.strip().upper()

    def _load_env_credentials(
            self, yaml_fallback: RevolutXCredentials
    ) -> Optional[RevolutXCredentials]:
        try:
            env_cfg = EnvironmentConfig()
            if env_cfg.revolut_x is not None:
                return env_cfg.revolut_x
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "EnvironmentConfig unavailable for Revolut X fallback: %s", exc
            )
        return yaml_fallback

    def _apply_resolved(self, credentials: ResolvedExchangeCredentials) -> None:
        self._api_key = credentials.api_key
        self._secret_key = credentials.secret_key
        self._extra_config = dict(credentials.extra_config or {})
        self._pairs_cache = None

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider

    def has_private_credentials(self) -> bool:
        """Return True when both API key and Ed25519 signing key are configured."""
        with self._lock:
            return bool(self._api_key and self._secret_key)

    def get_credentials_pair(self) -> tuple[Optional[str], Optional[str]]:
        """Return the configured (api_key, secret_key_pem) pair under lock."""
        with self._lock:
            return self._api_key, self._secret_key

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh Revolut X REST credentials and options at runtime."""
        with self._lock:
            self._apply_resolved(credentials)

    def builder(self) -> RevolutXRestBuilder:
        return RevolutXRestBuilder()

    def execute(self, builder: RevolutXRestBuilder) -> R:
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, RevolutXEndpoint):
            raise ValueError("Invalid builder type for RevolutXRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees()

        raw_response = self.execute_raw(builder)
        mapper = builder.mapper()
        return mapper.map(raw_response) if mapper else raw_response

    def execute_raw(self, builder: RevolutXRestBuilder) -> Any:
        """Execute a Revolut X REST builder and return the raw parsed JSON payload."""
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, RevolutXEndpoint):
            raise ValueError("Invalid builder type for RevolutXRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees()

        with self._lock:
            region = self._extra_config.get("region")
            base_url = self._base_url

        if region and not endpoint.private:
            builder.set_region(str(region))

        if endpoint.local_op == "instrument_metadata":
            return self._fetch_pairs_cached(builder, base_url, str(region or ""))

        if endpoint.local_op == "candles":
            return self._execute_candles(builder, base_url)

        if endpoint.local_op in ("get_order", "cancel_order"):
            raw_client_id = str(builder.get_params().pop("_client_order_id", ""))
            if raw_client_id:
                venue_id = self._resolve_venue_order_id(raw_client_id)
                builder.replace_path_order_id(venue_id)

        response = self._send_signed_request(builder, base_url)
        if endpoint.local_op in (
                "create_order",
                "get_open_orders",
                "get_historical_orders",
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
            else RevolutXBaseMapper.DEFAULT_MAKER_FEE_PCT
        )
        taker_pct = (
            Decimal(str(raw_taker))
            if raw_taker is not None
            else RevolutXBaseMapper.DEFAULT_TAKER_FEE_PCT
        )
        return Fees(maker_fee_pct=maker_pct, taker_fee_pct=taker_pct)

    def _fetch_pairs_cached(
            self, builder: RevolutXRestBuilder, base_url: str, region_key: str
    ) -> Any:
        now = time.monotonic()
        with self._lock:
            if self._pairs_cache is not None:
                cached_region, cached_at, cached_payload = self._pairs_cache
                if (
                        cached_region == region_key
                        and (now - cached_at) < self.METADATA_CACHE_TTL_SEC
                ):
                    return cached_payload

        response = self._send_signed_request(builder, base_url)
        if isinstance(response, dict):
            with self._lock:
                self._pairs_cache = (region_key, time.monotonic(), response)
        return response

    def _execute_candles(self, builder: RevolutXRestBuilder, base_url: str) -> dict[str, Any]:
        endpoint = builder.get_endpoint()
        assert endpoint is not None
        params = dict(builder.get_params())
        since = params.get("since")
        until = params.get("until")
        if since is None or until is None or (until - since) <= self.MAX_CANDLE_WINDOW_MS:
            return self._send_signed_request(builder, base_url)

        combined: dict[int, dict[str, Any]] = {}
        cursor = int(since)
        end_ms = int(until)
        while cursor < end_ms:
            window_end = min(cursor + self.MAX_CANDLE_WINDOW_MS, end_ms)
            window_builder = RevolutXRestBuilder()
            window_builder._set_endpoint(  # pylint: disable=protected-access
                endpoint, params={**params, "since": cursor, "until": window_end}
            )
            payload = self._send_signed_request(window_builder, base_url)
            self._merge_candle_window(combined, payload)
            if window_end <= cursor:
                break
            cursor = window_end

        return {"data": [combined[ts] for ts in sorted(combined)]}

    @staticmethod
    def _merge_candle_window(combined: dict[int, dict[str, Any]], payload: Any) -> None:
        items = payload.get("data") or [] if isinstance(payload, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("start") is not None:
                combined[int(item["start"])] = item

    def _send_signed_request(self, builder: RevolutXRestBuilder, base_url: str) -> Any:
        endpoint = builder.get_endpoint()
        assert endpoint is not None
        if endpoint.private:
            with self._lock:
                api_key = self._api_key
                secret_key = self._secret_key
            if not api_key or not secret_key:
                raise ValueError("Revolut X credentials are not configured.")
            builder.sign(api_key, secret_key, base_url)
        request = builder.build_request(base_url)
        return RequestHelper.execute_request(request)

    def _record_order_mappings(
            self, response: Any, request_body: Optional[dict[str, Any]] = None
    ) -> None:
        if not isinstance(response, dict):
            return
        data = response.get("data", response)
        items = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
        req_client_id = (
            request_body.get("client_order_id") if isinstance(request_body, dict) else None
        )
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                venue_id = item.get("venue_order_id") or item.get("id")
                client_id = item.get("client_order_id") or req_client_id
                if client_id and venue_id:
                    self._client_to_venue_order_id[str(client_id)] = str(venue_id)

    def _resolve_venue_order_id(self, order_id: str) -> str:
        with self._lock:
            cached = self._client_to_venue_order_id.get(order_id)
            base_url = self._base_url
        if cached:
            return cached

        now_ms = int(time.time() * 1000)
        lookups = (
            self.builder().get_open_orders(),
            self.builder().get_historical_orders(
                start_date_ms=now_ms - self.THIRTY_DAYS_MS,
                end_date_ms=now_ms,
                limit=500,
            ),
        )
        for lookup_builder in lookups:
            try:
                payload = self._send_signed_request(lookup_builder, base_url)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.debug(
                    "Venue order lookup failed on %s: %s", self._provider, exc
                )
                continue
            self._record_order_mappings(payload)
            with self._lock:
                resolved = self._client_to_venue_order_id.get(order_id)
            if resolved:
                return resolved

        return order_id
