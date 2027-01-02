from __future__ import annotations

from decimal import Decimal, InvalidOperation
import os
import threading
import time
from typing import Any, ClassVar, Optional

import ccxt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dotenv import dotenv_values

from src.configuration.environment_config import EnvironmentConfig
from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.database.repositories.providers.postgres_exchange_credential_repository import (
    PostgresExchangeCredentialRepository,
)
from src.entities.exchange_credential import (
    ExchangeCredential,
    ProviderSpec,
    ResolvedExchangeCredentials,
)
from src.exchange.clients.alpaca.alpaca_rest_builder import AlpacaRestBuilder
from src.exchange.clients.ccxt.ccxt_config_helper import CCXTClientConfigHelper
from src.exchange.clients.cryptodotcom.cryptodotcom_rest_builder import (
    CryptoDotComRestBuilder,
)
from src.exchange.clients.ibkr.ibkr_session import (
    IBKRConnectionSettings,
    IBKRSessionManager,
    IBKRSessionRegistry,
)
from src.exchange.clients.revolutx.revolutx_rest_builder import RevolutXRestBuilder
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.exchange.managers.rest_manager import RestManager
from src.exchange.managers.websocket_manager import WebSocketManager
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.security.credential_cipher import CredentialCipher
from src.trading.helpers.request_helper import RequestHelper


class ExchangeCredentialManager(ExchangeCredentialProvider, ApplicationLoggingMixin):
    """Manages DB-backed exchange credentials, env fallbacks, and runtime reload."""

    _PROVIDER_SPECS: ClassVar[tuple[ProviderSpec, ...]] = (
        ProviderSpec(
            provider=ExchangeProvidersEnum.CRYPTO_DOT_COM.value,
            display_name="Crypto.com",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.CCXT_BINANCE.value,
            display_name="Binance",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.CCXT_KRAKEN.value,
            display_name="Kraken",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.CCXT_COINBASE.value,
            display_name="Coinbase",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.CCXT_BYBIT.value,
            display_name="Bybit",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.CCXT_KUCOIN.value,
            display_name="KuCoin",
            auth_type="hmac",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.REVOLUT_X.value,
            display_name="Revolut X",
            auth_type="ed25519",
            supports_region=True,
            supports_fee_overrides=True,
            default_maker_fee_pct="0.00",
            default_taker_fee_pct="0.09",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.ALPACA.value,
            display_name="Alpaca",
            auth_type="hmac",
            market_type="tradfi",
            supports_trading_mode=True,
            supports_data_feed=True,
            supports_fee_overrides=True,
            default_maker_fee_pct="0.00",
            default_taker_fee_pct="0.00",
        ),
        ProviderSpec(
            provider=ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
            display_name="Interactive Brokers",
            auth_type="gateway",
            market_type="tradfi",
            supports_fee_overrides=True,
            default_maker_fee_pct="0.00",
            default_taker_fee_pct="0.05",
        ),
    )

    _CCXT_CLASSES: ClassVar[dict[str, type]] = {
        ExchangeProvidersEnum.CCXT_BINANCE.value: ccxt.binance,
        ExchangeProvidersEnum.CCXT_KRAKEN.value: ccxt.kraken,
        ExchangeProvidersEnum.CCXT_COINBASE.value: ccxt.coinbase,
        ExchangeProvidersEnum.CCXT_BYBIT.value: ccxt.bybit,
        ExchangeProvidersEnum.CCXT_KUCOIN.value: ccxt.kucoin,
    }

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            db_manager: DatabaseManager,
            environment_config: Optional[EnvironmentConfig] = None,
            rest_manager: Optional[RestManager] = None,
            websocket_manager: Optional[WebSocketManager] = None,
            cipher: Optional[CredentialCipher] = None,
    ) -> None:
        self._db_manager = db_manager
        self._environment_config = environment_config
        self._rest_manager = rest_manager
        self._websocket_manager = websocket_manager
        self._lock = threading.RLock()
        self._cipher = cipher or self._build_default_cipher(environment_config)

    @staticmethod
    def _build_default_cipher(
            environment_config: Optional[EnvironmentConfig],
    ) -> CredentialCipher:
        if environment_config is not None:
            try:
                key = environment_config.credential_encryption_key
            except AttributeError:
                key = None
            if key is not None:
                return CredentialCipher(key.get_secret_value())
        env_key = os.getenv("CREDENTIAL_ENCRYPTION_KEY")
        if env_key and env_key.strip():
            return CredentialCipher(env_key)
        try:
            dotenv_key = dotenv_values(".env").get("CREDENTIAL_ENCRYPTION_KEY")
        except OSError:
            dotenv_key = None
        if isinstance(dotenv_key, str) and dotenv_key.strip():
            return CredentialCipher(dotenv_key)
        return CredentialCipher(None)

    def attach_managers(
            self,
            rest_manager: RestManager,
            websocket_manager: WebSocketManager,
    ) -> None:
        """Attach REST and WebSocket managers for runtime credential hot-reload."""
        with self._lock:
            self._rest_manager = rest_manager
            self._websocket_manager = websocket_manager

    def _decrypt_secret_key(
            self, spec: ProviderSpec, encrypted: Optional[str]
    ) -> Optional[str]:
        decrypted = self._cipher.decrypt(encrypted)
        if spec.auth_type == "ed25519":
            return self._normalize_pem(decrypted)
        return decrypted

    def apply_database_credentials(self) -> None:
        """Push any database-stored credentials to already-registered exchange services."""
        for spec in self._PROVIDER_SPECS:
            db_cred = self._resolve_from_db(spec.provider)
            if db_cred is None:
                continue
            resolved = ResolvedExchangeCredentials(
                provider=spec.provider,
                api_key=self._cipher.decrypt(db_cred.api_key),
                secret_key=self._decrypt_secret_key(spec, db_cred.secret_key),
                extra_config=dict(db_cred.extra_config or {}),
                source="database",
            )
            self._reload_provider_services(spec.provider, resolved)

    @classmethod
    def get_provider_specs(cls) -> tuple[ProviderSpec, ...]:
        """Return ordered provider metadata specifications."""
        return cls._PROVIDER_SPECS

    @classmethod
    def _get_spec(cls, provider: str | ExchangeProvidersEnum) -> ProviderSpec:
        name = (
            provider.value
            if isinstance(provider, ExchangeProvidersEnum)
            else str(provider).strip().upper()
        )
        for spec in cls._PROVIDER_SPECS:
            if spec.provider == name:
                return spec
        raise ValueError(f"Unsupported exchange provider: '{provider}'")

    def _get_env_config(self) -> Optional[EnvironmentConfig]:
        if self._environment_config is not None:
            return self._environment_config
        try:
            return EnvironmentConfig()
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("EnvironmentConfig unavailable for fallback: %s", exc)
            return None

    @staticmethod
    def _normalize_pem(private_key: Optional[str]) -> Optional[str]:
        if private_key is None:
            return None
        cleaned = private_key.strip().replace("\\n", "\n")
        return cleaned or None

    @staticmethod
    def validate_ed25519_private_key(private_key: str) -> str:
        """Validate and normalize an Ed25519 PEM private key."""
        normalized = ExchangeCredentialManager._normalize_pem(private_key)
        if not normalized:
            raise ValueError("Ed25519 private key cannot be empty.")
        try:
            loaded = serialization.load_pem_private_key(
                normalized.encode("utf-8"),
                password=None,
            )
        except Exception as exc:
            raise ValueError(
                "Invalid private key PEM format. Provide an unencrypted Ed25519 PEM key."
            ) from exc
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("Private key must be an Ed25519 key.")
        return normalized

    def _resolve_from_db(self, provider_name: str) -> Optional[ExchangeCredential]:
        try:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresExchangeCredentialRepository)
                cred = repo.get_by_provider(provider_name)
                return cred if isinstance(cred, ExchangeCredential) else None
        except Exception as exc:
            self.app_logger.error(
                "Failed to read exchange credentials for %s from DB: %s",
                provider_name,
                exc,
            )
            raise

    def _resolve_from_env(self, provider_name: str) -> ResolvedExchangeCredentials:
        env_cfg = self._get_env_config()
        if provider_name == ExchangeProvidersEnum.CRYPTO_DOT_COM.value:
            return self._resolve_crypto_dot_com_from_env(env_cfg)
        if provider_name == ExchangeProvidersEnum.REVOLUT_X.value:
            return self._resolve_revolut_x_from_env(env_cfg)
        if provider_name == ExchangeProvidersEnum.ALPACA.value:
            return self._resolve_alpaca_from_env(env_cfg)
        if provider_name == ExchangeProvidersEnum.INTERACTIVE_BROKERS.value:
            return self._resolve_interactive_brokers_from_env(env_cfg)

        if env_cfg is None:
            return ResolvedExchangeCredentials(provider=provider_name, source="none")

        try:
            creds = env_cfg.ccxt_providers.get_provider_credentials(provider_name)
        except AttributeError:
            return ResolvedExchangeCredentials(provider=provider_name, source="none")
        if creds is None:
            return ResolvedExchangeCredentials(provider=provider_name, source="none")

        api_key = creds.api_key.strip() if creds.api_key else None
        secret_key = creds.secret_key.get_secret_value() if creds.secret_key else None

        has_any = bool(api_key or secret_key)
        return ResolvedExchangeCredentials(
            provider=provider_name,
            api_key=api_key,
            secret_key=secret_key,
            extra_config={},
            source="env" if has_any else "none",
        )

    def _resolve_revolut_x_from_env(
            self, env_cfg: Optional[EnvironmentConfig]
    ) -> ResolvedExchangeCredentials:
        provider_name = ExchangeProvidersEnum.REVOLUT_X.value
        revx_cfg = None
        if env_cfg is not None:
            try:
                revx_cfg = env_cfg.revolut_x
            except AttributeError:
                revx_cfg = None

        if revx_cfg is None:
            revx_cfg = ExchangesConfig().revolut_x

        api_key = revx_cfg.api_key.strip() if revx_cfg.api_key else None
        secret_key: Optional[str] = None
        try:
            secret_key = revx_cfg.resolve_secret_key()
        except OSError as exc:
            self.app_logger.warning(
                "Unable to read Revolut X secret key path from env: %s", exc
            )

        extra_config: dict[str, Any] = {}
        if revx_cfg.region:
            extra_config["region"] = revx_cfg.region.strip().upper()

        has_any = bool(api_key or secret_key or extra_config)
        return ResolvedExchangeCredentials(
            provider=provider_name,
            api_key=api_key,
            secret_key=secret_key,
            extra_config=extra_config,
            source="env" if has_any else "none",
        )

    def _resolve_alpaca_from_env(
            self, env_cfg: Optional[EnvironmentConfig]
    ) -> ResolvedExchangeCredentials:
        provider_name = ExchangeProvidersEnum.ALPACA.value
        alpaca_cfg = None
        if env_cfg is not None:
            try:
                alpaca_cfg = env_cfg.alpaca
            except AttributeError:
                alpaca_cfg = None

        yaml_cfg = ExchangesConfig().alpaca
        api_key = (
            alpaca_cfg.api_key.strip()
            if alpaca_cfg is not None and alpaca_cfg.api_key
            else (yaml_cfg.api_key.strip() if yaml_cfg.api_key else None)
        )
        secret_obj = (
            alpaca_cfg.secret_key
            if alpaca_cfg is not None and alpaca_cfg.secret_key is not None
            else yaml_cfg.secret_key
        )
        secret_key = (
            secret_obj.get_secret_value().strip()
            if secret_obj is not None
            else None
        ) or None

        extra_config: dict[str, Any] = {}
        if alpaca_cfg is not None:
            if alpaca_cfg.trading_mode:
                extra_config["trading_mode"] = alpaca_cfg.trading_mode.strip().lower()
            if alpaca_cfg.data_feed:
                extra_config["data_feed"] = alpaca_cfg.data_feed.strip().lower()
            if alpaca_cfg.extended_hours is not None:
                extra_config["extended_hours"] = bool(alpaca_cfg.extended_hours)

        has_credentials = bool(api_key or secret_key)
        if has_credentials:
            if "trading_mode" not in extra_config and yaml_cfg.trading_mode:
                extra_config["trading_mode"] = yaml_cfg.trading_mode.strip().lower()
            if "data_feed" not in extra_config and yaml_cfg.data_feed:
                extra_config["data_feed"] = yaml_cfg.data_feed.strip().lower()
            if (
                    "extended_hours" not in extra_config
                    and yaml_cfg.extended_hours is not None
            ):
                extra_config["extended_hours"] = bool(yaml_cfg.extended_hours)

        has_any = bool(api_key or secret_key or extra_config)
        return ResolvedExchangeCredentials(
            provider=provider_name,
            api_key=api_key,
            secret_key=secret_key,
            extra_config=extra_config,
            source="env" if has_any else "none",
        )

    def _resolve_interactive_brokers_from_env(
            self, env_cfg: Optional[EnvironmentConfig]
    ) -> ResolvedExchangeCredentials:
        provider_name = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value
        if env_cfg is None or env_cfg.interactive_brokers is None:
            return ResolvedExchangeCredentials(provider=provider_name, source="none")

        ibkr_cfg = env_cfg.interactive_brokers
        extra_config: dict[str, Any] = {}
        raw_values = ibkr_cfg.model_dump()
        for key in (
            "host",
            "port",
            "client_id",
            "account_id",
            "trading_mode",
            "market_data_type",
            "use_settled_cash",
            "readonly",
            "managed_sidecar",
        ):
            value = raw_values.get(key)
            if value is not None:
                extra_config[key] = value

        has_target = bool(extra_config.get("host") and extra_config.get("port"))
        if has_target and "trading_mode" not in extra_config:
            extra_config["trading_mode"] = IBKRConnectionSettings.infer_trading_mode(
                int(extra_config["port"])
            )
        return ResolvedExchangeCredentials(
            provider=provider_name,
            extra_config=extra_config,
            source="env" if extra_config else "none",
        )

    @staticmethod
    def _resolve_crypto_dot_com_from_env(
            env_cfg: Optional[EnvironmentConfig],
    ) -> ResolvedExchangeCredentials:
        provider_name = ExchangeProvidersEnum.CRYPTO_DOT_COM.value
        api_key: Optional[str] = None
        secret_key: Optional[str] = None

        if env_cfg is not None:
            try:
                crypto_cfg = env_cfg.crypto_dot_com
            except AttributeError:
                crypto_cfg = None
            if crypto_cfg is not None:
                api_key = crypto_cfg.api_key
                if crypto_cfg.secret_key:
                    secret_key = crypto_cfg.secret_key.get_secret_value()

        if not api_key or not secret_key:
            ex_cfg = ExchangesConfig().crypto_dot_com
            api_key = api_key or ex_cfg.api_key
            if not secret_key and ex_cfg.secret_key:
                secret_key = ex_cfg.secret_key.get_secret_value()

        has_any = bool(api_key or secret_key)
        return ResolvedExchangeCredentials(
            provider=provider_name,
            api_key=api_key,
            secret_key=secret_key,
            source="env" if has_any else "none",
        )

    def resolve_credentials(
            self, provider: str | ExchangeProvidersEnum
    ) -> ResolvedExchangeCredentials:
        """Resolve credentials for a provider, preferring database over .env fallback."""
        spec = self._get_spec(provider)
        db_cred = self._resolve_from_db(spec.provider)
        if db_cred is not None:
            api_key = self._cipher.decrypt(db_cred.api_key)
            secret_key = self._decrypt_secret_key(spec, db_cred.secret_key)
            return ResolvedExchangeCredentials(
                provider=spec.provider,
                api_key=api_key,
                secret_key=secret_key,
                extra_config=dict(db_cred.extra_config or {}),
                source="database",
            )
        return self._resolve_from_env(spec.provider)

    @staticmethod
    def _mask_api_key(api_key: Optional[str]) -> Optional[str]:
        if not api_key:
            return None
        if len(api_key) > 4:
            return f"••••••••{api_key[-4:]}"
        return "••••••••"

    def _build_status_dict(
            self, spec: ProviderSpec, resolved: ResolvedExchangeCredentials
    ) -> dict[str, Any]:
        if spec.auth_type == "gateway":
            has_credentials = bool(
                resolved.source != "none"
                and resolved.extra_config.get("host")
                and resolved.extra_config.get("port")
            )
            gateway_status = IBKRSessionRegistry.get_status_snapshot(spec.provider)
        else:
            has_credentials = bool(resolved.api_key and resolved.secret_key)
            gateway_status = None

        return {
            "provider": spec.provider,
            "display_name": spec.display_name,
            "auth_type": spec.auth_type,
            "market_type": spec.market_type,
            "supports_region": spec.supports_region,
            "supports_trading_mode": spec.supports_trading_mode,
            "supports_data_feed": spec.supports_data_feed,
            "supports_fee_overrides": spec.supports_fee_overrides,
            "default_maker_fee_pct": spec.default_maker_fee_pct,
            "default_taker_fee_pct": spec.default_taker_fee_pct,
            "has_credentials": has_credentials,
            "credential_source": resolved.source,
            "masked_api_key": self._mask_api_key(resolved.api_key),
            "has_secret_key": bool(resolved.secret_key),
            "extra_config": dict(resolved.extra_config or {}),
            "gateway_status": gateway_status,
        }

    def list_providers_status(self) -> list[dict[str, Any]]:
        """Return sanitized credential status for all supported live exchanges."""
        db_map: dict[str, ExchangeCredential] = {}
        try:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresExchangeCredentialRepository)
                for cred in repo.get_all():
                    db_map[cred.provider] = cred
        except Exception as exc:
            self.app_logger.error("Failed to list exchange credentials from DB: %s", exc)
            raise

        statuses: list[dict[str, Any]] = []
        for spec in self._PROVIDER_SPECS:
            db_cred = db_map.get(spec.provider)
            if db_cred is not None:
                resolved = ResolvedExchangeCredentials(
                    provider=spec.provider,
                    api_key=self._cipher.decrypt(db_cred.api_key),
                    secret_key=self._decrypt_secret_key(spec, db_cred.secret_key),
                    extra_config=dict(db_cred.extra_config or {}),
                    source="database",
                )
            else:
                resolved = self._resolve_from_env(spec.provider)
            statuses.append(self._build_status_dict(spec, resolved))
        return statuses

    def save_credential(
            self,
            provider: str,
            api_key: Optional[str] = None,
            secret_key: Optional[str] = None,
            extra_config: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Persist encrypted credentials to DB and hot-reload active clients."""
        spec = self._get_spec(provider)

        clean_api_key = api_key.strip() if api_key is not None else None
        if clean_api_key == "":
            clean_api_key = None

        clean_secret_key = secret_key.strip() if secret_key is not None else None
        if clean_secret_key == "":
            clean_secret_key = None

        if clean_secret_key is not None and spec.auth_type == "ed25519":
            clean_secret_key = self.validate_ed25519_private_key(clean_secret_key)

        sanitized_extra = self._sanitize_extra_config(spec, extra_config)

        with self._lock:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresExchangeCredentialRepository)
                repo.save_credential(
                    provider=spec.provider,
                    api_key=self._cipher.encrypt(clean_api_key),
                    secret_key=self._cipher.encrypt(clean_secret_key),
                    extra_config=sanitized_extra,
                )

            resolved = self.resolve_credentials(spec.provider)
            self._reload_provider_services(spec.provider, resolved)
            return self._build_status_dict(spec, resolved)

    @staticmethod
    def _sanitize_extra_config(
            spec: ProviderSpec, extra_config: Optional[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        if extra_config is None:
            return None
        sanitized: dict[str, Any] = {}
        if spec.supports_region and "region" in extra_config:
            raw_region = extra_config["region"]
            if raw_region is None or str(raw_region).strip() == "":
                sanitized["region"] = None
            else:
                sanitized["region"] = str(raw_region).strip().upper()

        if spec.supports_trading_mode and "trading_mode" in extra_config:
            raw_mode = extra_config["trading_mode"]
            if raw_mode is None or str(raw_mode).strip() == "":
                sanitized["trading_mode"] = None
            else:
                mode = str(raw_mode).strip().lower()
                if mode not in ("paper", "live"):
                    raise ValueError(
                        "Invalid 'trading_mode'. Allowed values are 'paper' or 'live'."
                    )
                sanitized["trading_mode"] = mode

        if spec.supports_trading_mode and "extended_hours" in extra_config:
            raw_ext = extra_config["extended_hours"]
            if raw_ext is None or raw_ext == "":
                sanitized["extended_hours"] = None
            elif isinstance(raw_ext, bool):
                sanitized["extended_hours"] = raw_ext
            elif isinstance(raw_ext, str) and raw_ext.strip().lower() in (
                    "true",
                    "false",
            ):
                sanitized["extended_hours"] = raw_ext.strip().lower() == "true"
            else:
                raise ValueError(
                    "Invalid 'extended_hours'. Expected a boolean value."
                )

        if spec.supports_data_feed and "data_feed" in extra_config:
            raw_feed = extra_config["data_feed"]
            if raw_feed is None or str(raw_feed).strip() == "":
                sanitized["data_feed"] = None
            else:
                feed = str(raw_feed).strip().lower()
                if feed not in ("iex", "sip"):
                    raise ValueError(
                        "Invalid 'data_feed'. Allowed values are 'iex' or 'sip'."
                    )
                sanitized["data_feed"] = feed

        if spec.auth_type == "gateway":
            ExchangeCredentialManager._sanitize_gateway_extra_config(
                extra_config, sanitized
            )

        if spec.supports_fee_overrides:
            for field_name in ("maker_fee_pct", "taker_fee_pct"):
                if field_name not in extra_config:
                    continue
                raw_fee = extra_config[field_name]
                if raw_fee is None or str(raw_fee).strip() == "":
                    sanitized[field_name] = None
                    continue
                if isinstance(raw_fee, bool):
                    raise ValueError(
                        f"Invalid numeric value for '{field_name}'."
                    )
                cleaned_fee = str(raw_fee).strip()
                try:
                    numeric_fee = Decimal(cleaned_fee)
                except (InvalidOperation, ValueError, TypeError) as exc:
                    raise ValueError(
                        f"Invalid numeric value for '{field_name}'."
                    ) from exc
                if not numeric_fee.is_finite():
                    raise ValueError(
                        f"'{field_name}' must be a finite number."
                    )
                if numeric_fee < 0:
                    raise ValueError(f"'{field_name}' cannot be negative.")
                sanitized[field_name] = cleaned_fee
        return sanitized

    @staticmethod
    def _sanitize_gateway_extra_config(
            extra_config: dict[str, Any],
            sanitized: dict[str, Any],
    ) -> None:
        if "host" in extra_config:
            raw_host = str(extra_config["host"] or "").strip()
            if not raw_host or any(ch.isspace() for ch in raw_host):
                raise ValueError("Gateway host must be a non-empty hostname or IP.")
            sanitized["host"] = raw_host

        if "port" in extra_config and extra_config["port"] is not None:
            if isinstance(extra_config["port"], bool):
                raise ValueError("Gateway port must be an integer between 1 and 65535.")
            try:
                port = int(str(extra_config["port"]).strip())
            except ValueError as exc:
                raise ValueError(
                    "Gateway port must be an integer between 1 and 65535."
                ) from exc
            if port < 1 or port > 65535:
                raise ValueError("Gateway port must be between 1 and 65535.")
            sanitized["port"] = port

        if "client_id" in extra_config and extra_config["client_id"] is not None:
            if isinstance(extra_config["client_id"], bool):
                raise ValueError("Gateway client_id must be a non-negative integer.")
            try:
                client_id = int(str(extra_config["client_id"]).strip())
            except ValueError as exc:
                raise ValueError(
                    "Gateway client_id must be a non-negative integer."
                ) from exc
            if client_id < 0 or client_id > 999999:
                raise ValueError("Gateway client_id must be between 0 and 999999.")
            sanitized["client_id"] = client_id

        if "account_id" in extra_config:
            raw_account = extra_config["account_id"]
            if raw_account is None or str(raw_account).strip() == "":
                sanitized["account_id"] = None
            else:
                sanitized["account_id"] = str(raw_account).strip()

        if "trading_mode" in extra_config and extra_config["trading_mode"] is not None:
            mode = str(extra_config["trading_mode"]).strip().lower()
            if mode not in ("paper", "live"):
                raise ValueError("trading_mode must be 'paper' or 'live'.")
            sanitized["trading_mode"] = mode
        elif "port" in sanitized:
            sanitized["trading_mode"] = IBKRConnectionSettings.infer_trading_mode(
                int(sanitized["port"])
            )

        if (
            "market_data_type" in extra_config
            and extra_config["market_data_type"] is not None
        ):
            if isinstance(extra_config["market_data_type"], bool):
                raise ValueError("market_data_type must be 1, 2, 3, or 4.")
            try:
                md_type = int(str(extra_config["market_data_type"]).strip())
            except ValueError as exc:
                raise ValueError("market_data_type must be 1, 2, 3, or 4.") from exc
            if md_type not in (1, 2, 3, 4):
                raise ValueError("market_data_type must be 1, 2, 3, or 4.")
            sanitized["market_data_type"] = md_type

        for bool_field in ("use_settled_cash", "readonly", "managed_sidecar"):
            if bool_field in extra_config and extra_config[bool_field] is not None:
                val = extra_config[bool_field]
                if not isinstance(val, bool):
                    raise ValueError(f"'{bool_field}' must be a boolean.")
                sanitized[bool_field] = val

    def delete_credential(self, provider: str) -> bool:
        """Remove database-stored credentials and hot-reload fallback credentials."""
        spec = self._get_spec(provider)
        with self._lock:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresExchangeCredentialRepository)
                deleted = repo.delete_by_provider(spec.provider)
            resolved = self.resolve_credentials(spec.provider)
            self._reload_provider_services(spec.provider, resolved)
            return deleted

    @staticmethod
    def _find_service_case_insensitive(
            manager: RestManager | WebSocketManager,
            provider: str,
    ) -> Any:
        direct = manager.find(provider)
        if direct is not None:
            return direct
        target_upper = provider.strip().upper()
        for registered_name in manager.get_registered_services():
            if str(registered_name).strip().upper() == target_upper:
                return manager.find(registered_name)
        return None

    def _reload_provider_services(
            self, provider: str, resolved: ResolvedExchangeCredentials
    ) -> None:
        if self._rest_manager is not None:
            rest_service = self._find_service_case_insensitive(
                self._rest_manager, provider
            )
            if rest_service is not None:
                rest_service.reload_credentials(resolved)
        if self._websocket_manager is not None:
            ws_service = self._find_service_case_insensitive(
                self._websocket_manager, provider
            )
            if ws_service is not None:
                ws_service.reload_credentials(resolved)

    def test_connection(self, provider: str) -> dict[str, Any]:
        """Execute a read-only authenticated balance call to validate credentials."""
        spec = self._get_spec(provider)
        resolved = self.resolve_credentials(spec.provider)
        status_snapshot = self._build_status_dict(spec, resolved)
        if not status_snapshot["has_credentials"]:
            return {
                "provider": spec.provider,
                "status": "error",
                "message": f"No credentials configured for {spec.display_name}.",
            }

        started = time.perf_counter()
        message = f"Successfully authenticated with {spec.display_name}."
        try:
            if spec.provider == ExchangeProvidersEnum.CRYPTO_DOT_COM.value:
                self._test_crypto_dot_com_connection(resolved)
                message = f"Successfully authenticated with {spec.display_name}."
            elif spec.provider == ExchangeProvidersEnum.REVOLUT_X.value:
                self._test_revolut_x_connection(resolved)
                message = f"Successfully authenticated with {spec.display_name}."
            elif spec.provider == ExchangeProvidersEnum.ALPACA.value:
                mode_label = self._test_alpaca_connection(resolved)
                message = (
                    f"Successfully authenticated with {spec.display_name} "
                    f"({mode_label} mode)."
                )
            elif spec.provider == ExchangeProvidersEnum.INTERACTIVE_BROKERS.value:
                message = self._test_interactive_brokers_connection(resolved)
            else:
                self._test_ccxt_connection(spec.provider, resolved)
                message = f"Successfully authenticated with {spec.display_name}."
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return {
                "provider": spec.provider,
                "status": "connected",
                "latency_ms": latency_ms,
                "message": message,
            }
        except Exception as exc:  # pylint: disable=broad-except
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            sanitized = self._sanitize_error_message(str(exc), resolved)
            return {
                "provider": spec.provider,
                "status": "error",
                "latency_ms": latency_ms,
                "message": sanitized or f"Authentication test failed for {spec.display_name}.",
            }

    def validate_instrument(self, provider: str, symbol: str) -> dict[str, Any]:
        """Validate whether a symbol exists on the given exchange and return sizing constraints."""
        spec = self._get_spec(provider)
        normalized = symbol.strip().upper().replace("/", "_").replace("-", "_")
        if not normalized:
            raise ValueError("Instrument symbol must not be empty.")

        if self._rest_manager is None:
            return {
                "provider": spec.provider,
                "symbol": normalized,
                "status": "unavailable",
                "source": "unavailable",
                "message": f"Live validation is unavailable for {spec.display_name} in this runtime.",
                "instrument": None,
            }

        try:
            live = self._rest_manager.get_instrument_metadata(spec.provider, normalized)
        except (KeyError, RuntimeError, ValueError, OSError) as exc:
            self.app_logger.warning(
                "Unable to validate instrument %s on %s: %s",
                normalized,
                spec.provider,
                type(exc).__name__,
            )
            return {
                "provider": spec.provider,
                "symbol": normalized,
                "status": "unavailable",
                "source": "unavailable",
                "message": f"Could not reach {spec.display_name} to validate {normalized}.",
                "instrument": None,
            }

        if live is None:
            return {
                "provider": spec.provider,
                "symbol": normalized,
                "status": "not_found",
                "source": "exchange_api",
                "message": f"{normalized} was not found on {spec.display_name}.",
                "instrument": None,
            }

        return {
            "provider": spec.provider,
            "symbol": live.symbol,
            "status": "verified",
            "source": "exchange_api",
            "message": f"{live.symbol} verified on {spec.display_name}.",
            "instrument": {
                "exchange": live.exchange,
                "symbol": live.symbol,
                "min_quantity": str(live.min_quantity),
                "quantity_precision": live.quantity_precision,
                "quantity_step": str(live.quantity_step),
                "price_precision": live.price_precision,
                "min_price": str(live.min_price) if live.min_price is not None else None,
                "min_notional": str(live.min_notional) if live.min_notional is not None else None,
            },
        }

    @staticmethod
    def _test_crypto_dot_com_connection(
            resolved: ResolvedExchangeCredentials,
    ) -> None:
        base_url = ExchangesConfig().crypto_dot_com.rest_endpoint
        if not base_url:
            raise RuntimeError("Crypto.com REST endpoint is not configured.")
        builder = CryptoDotComRestBuilder().account_balance().sign(
            resolved.api_key or "",
            resolved.secret_key or "",
        )
        RequestHelper.execute_request(builder.build_request(base_url))

    @staticmethod
    def _test_revolut_x_connection(
            resolved: ResolvedExchangeCredentials,
    ) -> None:
        base_url = ExchangesConfig().revolut_x.rest_endpoint or "https://revx.revolut.com/api"
        clean_base = base_url.rstrip("/")
        builder = RevolutXRestBuilder().account_balance().sign(
            resolved.api_key or "",
            resolved.secret_key or "",
            clean_base,
        )
        RequestHelper.execute_request(builder.build_request(clean_base))

    @staticmethod
    def _test_alpaca_connection(
            resolved: ResolvedExchangeCredentials,
    ) -> str:
        alpaca_cfg = ExchangesConfig().alpaca
        raw_mode = str(
            (resolved.extra_config or {}).get("trading_mode")
            or alpaca_cfg.trading_mode
            or "paper"
        ).strip().lower()
        mode = "live" if raw_mode == "live" else "paper"
        base_url = (
            alpaca_cfg.live_rest_endpoint
            if mode == "live"
            else alpaca_cfg.paper_rest_endpoint
        )
        builder = AlpacaRestBuilder().account_summary().sign(
            resolved.api_key or "",
            resolved.secret_key or "",
        )
        payload = RequestHelper.execute_request(builder.build_request(base_url))
        if isinstance(payload, dict):
            account_status = str(payload.get("status") or "").upper()
            if account_status and account_status != "ACTIVE":
                raise RuntimeError(
                    f"Alpaca account status is '{account_status}' (expected ACTIVE)."
                )
        return mode.capitalize()

    @staticmethod
    def _test_interactive_brokers_connection(
            resolved: ResolvedExchangeCredentials,
    ) -> str:
        from ib_async import IB  # pylint: disable=import-outside-toplevel

        settings = IBKRConnectionSettings.from_extra_config(
            resolved.extra_config or {}
        )
        test_client_id = (settings.client_id + 100) % 900000 + 1
        ib = IB()
        try:
            ib.connect(
                host=settings.host,
                port=settings.port,
                clientId=test_client_id,
                readonly=True,
                timeout=5.0,
            )
            server_version = ib.client.serverVersion()
            accounts = ib.managedAccounts()
            account_label = ", ".join(accounts) if accounts else "none reported"
            message = (
                f"Connected to Interactive Brokers ({settings.trading_mode}) "
                f"at {settings.host}:{settings.port} "
                f"(server v{server_version}, accounts: {account_label})."
            )
            if (
                isinstance(server_version, int)
                and 0 < server_version < IBKRSessionManager.MIN_RECOMMENDED_SERVER_VERSION
            ):
                message += (
                    f" Warning: server version is below recommended "
                    f"{IBKRSessionManager.MIN_RECOMMENDED_SERVER_VERSION}."
                )
            return message
        finally:
            if ib.isConnected():
                ib.disconnect()

    @classmethod
    def _test_ccxt_connection(
            cls, provider: str, resolved: ResolvedExchangeCredentials
    ) -> None:
        exchange_class = cls._CCXT_CLASSES.get(provider)
        if exchange_class is None:
            raise ValueError(f"Unsupported CCXT provider '{provider}'.")
        config = CCXTClientConfigHelper.build_ccxt_config(resolved)
        exchange = exchange_class(config)
        exchange.fetch_balance()

    @staticmethod
    def _sanitize_error_message(
            message: str, resolved: ResolvedExchangeCredentials
    ) -> str:
        sanitized = message
        for secret in (resolved.api_key, resolved.secret_key):
            if secret:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return sanitized
