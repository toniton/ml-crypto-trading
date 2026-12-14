from __future__ import annotations

import threading
from typing import ClassVar, Optional

from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.cryptodotcom.cryptodotcom_rest_builder import (
    CryptoDotComRestBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.trading.helpers.request_helper import RequestHelper


class CryptoDotComRestService(ExchangeRestService):
    """REST service for Crypto.com Exchange."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.CRYPTO_DOT_COM.name.lower()
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        config = ExchangesConfig()
        self._provider = provider or ExchangeProvidersEnum.CRYPTO_DOT_COM.name.lower()
        self._credential_manager = credential_manager
        self._base_url = config.crypto_dot_com.rest_endpoint
        self._lock = threading.RLock()

        if credential_manager is not None:
            resolved = credential_manager.resolve_credentials(
                ExchangeProvidersEnum.CRYPTO_DOT_COM
            )
            self._api_key: Optional[str] = resolved.api_key
            self._secret_key: Optional[str] = resolved.secret_key
        else:
            self._api_key = config.crypto_dot_com.api_key
            raw_secret = config.crypto_dot_com.secret_key
            if raw_secret is None or isinstance(raw_secret, str):
                self._secret_key = raw_secret
            else:
                self._secret_key = raw_secret.get_secret_value()

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh Crypto.com REST API credentials at runtime."""
        with self._lock:
            self._api_key = credentials.api_key
            self._secret_key = credentials.secret_key

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider.upper()

    def execute(self, builder: CryptoDotComRestBuilder) -> R:
        if not isinstance(builder, CryptoDotComRestBuilder):
            raise ValueError("Invalid builder type for CryptoDotComRestService")

        endpoint = builder.get_endpoint()
        is_private = bool(endpoint.private) if endpoint is not None else False

        with self._lock:
            api_key = self._api_key
            secret_key = self._secret_key
            base_url = self._base_url

        if is_private:
            if not api_key or not secret_key:
                raise ValueError(
                    "Crypto.com private API credentials are not configured."
                )
            builder.sign(api_key, secret_key)

        request = builder.build_request(base_url)
        response_data = RequestHelper.execute_request(request)
        mapper = builder.mapper()
        return mapper.map(response_data) if mapper else response_data

    def builder(self) -> CryptoDotComRestBuilder:
        return CryptoDotComRestBuilder()
