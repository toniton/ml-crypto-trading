from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppEnvEnum(str, Enum):
    STAGING = 'staging'
    PRODUCTION = 'production'


class ExchangeCredentials(BaseModel):
    api_key: Optional[str] = None
    secret_key: Optional[SecretStr] = None

    model_config = SettingsConfigDict(extra='ignore')


class RevolutXCredentials(ExchangeCredentials):
    """Credentials and optional region setting for Revolut X (Ed25519)."""

    secret_key_path: Optional[str] = None
    region: Optional[str] = None

    def resolve_secret_key(self) -> Optional[str]:
        """Return normalized PEM private key from inline secret or PEM file path."""
        if self.secret_key is not None:
            raw = self.secret_key.get_secret_value().strip()
            if raw:
                return raw.replace("\\n", "\n")
        if self.secret_key_path:
            with open(self.secret_key_path, "r", encoding="utf-8") as handle:
                raw_file = handle.read().strip()
            return raw_file or None
        return None


class RobinhoodCredentials(ExchangeCredentials):
    """Credentials and options for native Robinhood Crypto API (Ed25519)."""

    secret_key_path: Optional[str] = None
    api_version: Optional[str] = None
    account_number: Optional[str] = None
    candle_source_exchange: Optional[str] = None

    def resolve_secret_key(self) -> Optional[str]:
        """Return normalized Ed25519 key (Base64 seed or PEM) from secret or file."""
        if self.secret_key is not None:
            raw = self.secret_key.get_secret_value().strip()
            if raw:
                return raw.replace("\\n", "\n") if raw.startswith("-----BEGIN") else raw
        if self.secret_key_path:
            with open(self.secret_key_path, "r", encoding="utf-8") as handle:
                raw_file = handle.read().strip()
            return raw_file or None
        return None


class CCXTProviderSettings(BaseModel):
    binance: ExchangeCredentials = Field(default_factory=ExchangeCredentials)
    kraken: ExchangeCredentials = Field(default_factory=ExchangeCredentials)
    coinbase: ExchangeCredentials = Field(default_factory=ExchangeCredentials)
    bybit: ExchangeCredentials = Field(default_factory=ExchangeCredentials)
    kucoin: ExchangeCredentials = Field(default_factory=ExchangeCredentials)

    model_config = SettingsConfigDict(extra='ignore')

    def get_provider_credentials(self, provider: Any) -> Optional[ExchangeCredentials]:
        key = provider.name if isinstance(provider, Enum) else str(provider).upper()
        provider_map: dict[str, ExchangeCredentials] = {
            "BINANCE": self.binance,
            "KRAKEN": self.kraken,
            "COINBASE": self.coinbase,
            "BYBIT": self.bybit,
            "KUCOIN": self.kucoin,
        }
        for token, creds in provider_map.items():
            if token in key:
                return creds
        return None


class EnvironmentConfig(BaseSettings):
    app_env: AppEnvEnum
    database_connection_host: str = Field()
    crypto_dot_com: Optional[ExchangeCredentials] = None
    revolut_x: Optional[RevolutXCredentials] = None
    robinhood_crypto: Optional[RobinhoodCredentials] = None
    credential_encryption_key: Optional[SecretStr] = None
    postgres_user: Optional[str] = None
    postgres_database: Optional[str] = None
    postgres_password: Optional[SecretStr] = None
    postgres_pool_size: int = Field(default=20)
    postgres_max_overflow: int = Field(default=20)
    postgres_pool_timeout: float = Field(default=30.0)
    postgres_pool_recycle: int = Field(default=1800)
    log_dir: str = Field(default='.')
    log_level: Optional[str] = Field(default=None)
    tenant_user_id: str = Field(default='default')

    # Nested CCXT provider settings
    ccxt_providers: CCXTProviderSettings = Field(default_factory=CCXTProviderSettings)

    @model_validator(mode='after')
    def set_default_log_level(self) -> 'EnvironmentConfig':
        if self.log_level is None:
            if self.app_env == AppEnvEnum.STAGING:
                self.log_level = 'DEBUG'
            else:
                self.log_level = 'INFO'
        return self

    model_config = SettingsConfigDict(env_file=".env", extra='ignore', env_nested_delimiter='__')
