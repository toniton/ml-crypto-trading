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
from src.exchange.clients.ccxt.ccxt_config_helper import CCXTClientConfigHelper
from src.exchange.clients.cryptodotcom.cryptodotcom_rest_builder import (
    CryptoDotComRestBuilder,
)
from src.exchange.clients.revolutx.revolutx_rest_builder import RevolutXRestBuilder
from src.exchange.clients.robinhood.robinhood_rest_builder import RobinhoodRestBuilder
from src.exchange.clients.robinhood.robinhood_signer import RobinhoodSigner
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
            provider=ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value,
            display_name="Robinhood Crypto",
            auth_type="ed25519",
            supports_region=False,
            supports_fee_overrides=True,
            default_maker_fee_pct="0.00",
            default_taker_fee_pct="0.00",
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
        if spec.auth_type == "ed25519" and decrypted is not None:
            if decrypted.strip().startswith("-----BEGIN"):
                return self._normalize_pem(decrypted)
            return decrypted.strip() or None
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

    @staticmethod
    def validate_robinhood_ed25519_key(private_key: str) -> str:
        """Validate a Robinhood Crypto Ed25519 key (Base64 seed or PKCS#8 PEM)."""
        cleaned = private_key.strip()
        if cleaned.startswith("-----BEGIN"):
            cleaned = cleaned.replace("\\n", "\n")
        RobinhoodSigner.load_ed25519_key(cleaned)
        return cleaned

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
        if provider_name == ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value:
            return self._resolve_robinhood_crypto_from_env(env_cfg)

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

    def _resolve_robinhood_crypto_from_env(
            self, env_cfg: Optional[EnvironmentConfig]
    ) -> ResolvedExchangeCredentials:
        provider_name = ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value
        rh_cfg = None
        if env_cfg is not None:
            try:
                rh_cfg = env_cfg.robinhood_crypto
            except AttributeError:
                rh_cfg = None

        if rh_cfg is None:
            rh_cfg = ExchangesConfig().robinhood_crypto

        api_key = rh_cfg.api_key.strip() if rh_cfg.api_key else None
        secret_key: Optional[str] = None
        try:
            secret_key = rh_cfg.resolve_secret_key()
        except OSError as exc:
            self.app_logger.warning(
                "Unable to read Robinhood Crypto secret key path from env: %s", exc
            )

        extra_config: dict[str, Any] = {}
        if rh_cfg.api_version:
            extra_config["api_version"] = rh_cfg.api_version.strip().lower()
        if rh_cfg.account_number:
            extra_config["account_number"] = rh_cfg.account_number.strip()
        if rh_cfg.candle_source_exchange is not None:
            extra_config["candle_source_exchange"] = rh_cfg.candle_source_exchange.strip()

        has_any = bool(api_key or secret_key or extra_config)
        return ResolvedExchangeCredentials(
            provider=provider_name,
            api_key=api_key,
            secret_key=secret_key,
            extra_config=extra_config,
            source="env" if has_any else "none",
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
        has_credentials = bool(resolved.api_key and resolved.secret_key)

        return {
            "provider": spec.provider,
            "display_name": spec.display_name,
            "auth_type": spec.auth_type,
            "supports_region": spec.supports_region,
            "supports_fee_overrides": spec.supports_fee_overrides,
            "default_maker_fee_pct": spec.default_maker_fee_pct,
            "default_taker_fee_pct": spec.default_taker_fee_pct,
            "has_credentials": has_credentials,
            "credential_source": resolved.source,
            "masked_api_key": self._mask_api_key(resolved.api_key),
            "has_secret_key": bool(resolved.secret_key),
            "extra_config": dict(resolved.extra_config or {}),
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
            if spec.provider == ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value:
                clean_secret_key = self.validate_robinhood_ed25519_key(clean_secret_key)
            else:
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

        if spec.provider == ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value:
            if "api_version" in extra_config:
                raw_ver = extra_config["api_version"]
                if raw_ver is None or str(raw_ver).strip() == "":
                    sanitized["api_version"] = None
                else:
                    ver = str(raw_ver).strip().lower()
                    if ver not in ("v1", "v2"):
                        raise ValueError(
                            "Invalid 'api_version'. Expected 'v1' or 'v2'."
                        )
                    sanitized["api_version"] = ver
            if "candle_source_exchange" in extra_config:
                raw_source = extra_config["candle_source_exchange"]
                if raw_source is None or str(raw_source).strip() == "":
                    sanitized["candle_source_exchange"] = None
                else:
                    sanitized["candle_source_exchange"] = str(raw_source).strip().lower()
        return sanitized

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
        try:
            if spec.provider == ExchangeProvidersEnum.CRYPTO_DOT_COM.value:
                self._test_crypto_dot_com_connection(resolved)
            elif spec.provider == ExchangeProvidersEnum.REVOLUT_X.value:
                self._test_revolut_x_connection(resolved)
            elif spec.provider == ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value:
                self._test_robinhood_crypto_connection(resolved)
            else:
                self._test_ccxt_connection(spec.provider, resolved)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            return {
                "provider": spec.provider,
                "status": "connected",
                "latency_ms": latency_ms,
                "message": f"Successfully authenticated with {spec.display_name}.",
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
    def _test_robinhood_crypto_connection(
            resolved: ResolvedExchangeCredentials,
    ) -> None:
        base_url = (
            ExchangesConfig().robinhood_crypto.rest_endpoint
            or "https://trading.robinhood.com"
        )
        clean_base = base_url.rstrip("/")
        raw_version = str(resolved.extra_config.get("api_version") or "v1").strip().lower()
        api_version = raw_version if raw_version in ("v1", "v2") else "v1"
        builder = RobinhoodRestBuilder(api_version=api_version).accounts().sign(
            resolved.api_key or "",
            resolved.secret_key or "",
            clean_base,
        )
        RequestHelper.execute_request(builder.build_request(clean_base))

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
