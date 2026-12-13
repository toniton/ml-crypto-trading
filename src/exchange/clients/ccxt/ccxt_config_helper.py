from __future__ import annotations

from typing import Any, ClassVar, Optional

from src.configuration.environment_config import (
    EnvironmentConfig,
    RevolutXCredentials,
)
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class CCXTClientConfigHelper:
    """Shared credential resolution, config building, and symbol helpers for CCXT."""

    _PRIVATE_KEY_PROVIDERS: ClassVar[frozenset[str]] = frozenset(
        {ExchangeProvidersEnum.CCXT_REVOLUTX.value}
    )

    @staticmethod
    def resolve_credentials(
            provider: ExchangeProvidersEnum,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            logger: Optional[Any] = None,
    ) -> ResolvedExchangeCredentials:
        """Resolve runtime credentials from credential manager or EnvironmentConfig."""
        if credential_manager is not None:
            return credential_manager.resolve_credentials(provider)

        config = EnvironmentConfig()
        creds = config.ccxt_providers.get_provider_credentials(provider)  # pylint: disable=no-member
        if creds is None:
            return ResolvedExchangeCredentials(provider=provider.value, source="none")

        secret_key: Optional[str] = (
            creds.secret_key.get_secret_value() if creds.secret_key else None
        )
        extra_config: dict[str, Any] = {}
        if isinstance(creds, RevolutXCredentials):
            try:
                secret_key = creds.resolve_secret_key()
            except OSError as exc:
                if logger is not None:
                    logger.warning(
                        "Unable to read Revolut X secret key file: %s", exc
                    )
            if creds.region:
                extra_config["region"] = creds.region.strip().upper()

        return ResolvedExchangeCredentials(
            provider=provider.value,
            api_key=creds.api_key,
            secret_key=secret_key,
            extra_config=extra_config,
            source="env",
        )

    @classmethod
    def build_ccxt_config(
            cls,
            credentials: ResolvedExchangeCredentials,
            default_options: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Build CCXT constructor configuration dictionary from resolved credentials."""
        options: dict[str, Any] = dict(default_options or {})
        region = (
            credentials.extra_config.get("region")
            if credentials.extra_config
            else None
        )
        if region:
            options["region"] = region

        ccxt_config: dict[str, Any] = {
            "apiKey": credentials.api_key,
            "enableRateLimit": True,
        }
        if credentials.provider.strip().upper() in cls._PRIVATE_KEY_PROVIDERS:
            if credentials.secret_key:
                ccxt_config["privateKey"] = credentials.secret_key.replace("\\n", "\n")
        else:
            ccxt_config["secret"] = credentials.secret_key
        if options:
            ccxt_config["options"] = options
        return ccxt_config

    @staticmethod
    def normalize_symbol(symbol: Optional[str]) -> Optional[str]:
        """Normalize underscore/dash symbols (e.g. BTC_USD) into CCXT slash format."""
        if symbol is None:
            return None
        return symbol.replace("_", "/").replace("-", "/")

    @staticmethod
    def validate_timeframe(
            exchange: Any, provider: ExchangeProvidersEnum, timeframe: Optional[str]
    ) -> None:
        """Raise ValueError when an exchange defines timeframes and rejects this one."""
        supported_tfs = exchange.timeframes
        if (
                isinstance(supported_tfs, dict)
                and supported_tfs
                and timeframe not in supported_tfs
        ):
            raise ValueError(
                f"Timeframe '{timeframe}' is not supported by {provider.value}. "
                f"Supported: {sorted(supported_tfs.keys())}"
            )
