from __future__ import annotations

import base64
import importlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional, Protocol

import requests

from src.logging.application_logging_mixin import ApplicationLoggingMixin

_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_GCP_SM_BASE_URL = "https://secretmanager.googleapis.com/v1"
_TENANT_SANITIZE_PATTERN = re.compile(r"[^a-zA-Z0-9_-]")


class SecretProvider(Protocol):
    """Minimal secret retrieval interface across cloud and environment stores."""

    def get_secret(self, name: str) -> Optional[str]:
        """Return the trimmed secret value, or None when absent."""


class _RefreshableCredentials(Protocol):
    token: Optional[str]
    valid: bool

    def refresh(self, request: object) -> None:
        """Refresh the OAuth access token."""


class _SsmExceptions(Protocol):
    ParameterNotFound: type[BaseException]


class _SsmClient(Protocol):
    exceptions: _SsmExceptions

    def get_parameter(self, **kwargs: object) -> dict[str, object]:
        """Retrieve a parameter from AWS SSM Parameter Store."""


@dataclass(frozen=True)
class SecretBackendOverrides:
    """Optional provider overrides for dependency injection and testing."""

    gcp_provider: Optional[SecretProvider] = None
    aws_provider: Optional[SecretProvider] = None
    env_provider: Optional[SecretProvider] = None


@dataclass(frozen=True)
class ExchangeSecretBundle:
    """Resolved exchange credential values and provenance label."""

    api_key: Optional[str] = None
    secret_key: Optional[str] = None
    extra_config: dict[str, str] = field(default_factory=dict)
    source: str = "none"

    @property
    def has_any(self) -> bool:
        """Return True if either API key or secret key was resolved."""
        return bool(self.api_key or self.secret_key)


class EnvSecretProvider:
    """Reads trimmed secrets from process environment variables."""

    def get_secret(self, name: str) -> Optional[str]:
        raw = os.getenv(name)
        if raw is None:
            return None
        cleaned = raw.strip()
        return cleaned or None


class GcpSecretManagerProvider(ApplicationLoggingMixin):
    """Fetches secrets from GCP Secret Manager REST API v1 using ADC."""

    def __init__(
        self,
        project_id: Optional[str] = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        env_project = (
            os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or ""
        ).strip()
        self._project_id = (project_id or env_project).strip() or None
        self._timeout_seconds = float(timeout_seconds)
        self._credentials: Optional[_RefreshableCredentials] = None
        self._detected_project: Optional[str] = None

    def _acquire_token_and_project(self) -> tuple[str, Optional[str]]:
        if self._credentials is None:
            try:
                google_auth = importlib.import_module("google.auth")
            except ImportError as exc:
                raise RuntimeError(
                    "google-auth is required for GCP Secret Manager lookups."
                ) from exc
            credentials, detected_project = google_auth.default(
                scopes=[_CLOUD_PLATFORM_SCOPE]
            )
            self._credentials = credentials
            self._detected_project = (
                detected_project.strip()
                if isinstance(detected_project, str) and detected_project.strip()
                else None
            )

        if not self._credentials.valid or not self._credentials.token:
            try:
                auth_requests = importlib.import_module(
                    "google.auth.transport.requests"
                )
            except ImportError as exc:
                raise RuntimeError(
                    "google-auth is required for GCP Secret Manager lookups."
                ) from exc
            self._credentials.refresh(auth_requests.Request())

        token = self._credentials.token
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("GCP ADC returned an empty access token.")
        project = self._project_id or self._detected_project
        return token, project

    def _build_resource_path(self, name: str, project_id: Optional[str]) -> str:
        clean = name.strip()
        if clean.startswith("projects/"):
            if "/versions/" in clean:
                return clean
            return f"{clean.rstrip('/')}/versions/latest"
        if not project_id:
            raise RuntimeError(
                "GCP project ID is required for Secret Manager lookup "
                "(set GCP_PROJECT_ID or GOOGLE_CLOUD_PROJECT)."
            )
        return f"projects/{project_id}/secrets/{clean}/versions/latest"

    def get_secret(self, name: str) -> Optional[str]:
        """Access a GCP Secret Manager secret version; returns None on 404."""
        token, project_id = self._acquire_token_and_project()
        resource = self._build_resource_path(name, project_id)
        url = f"{_GCP_SM_BASE_URL}/{resource}:access"
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=self._timeout_seconds,
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise RuntimeError(
                f"GCP Secret Manager returned HTTP {response.status_code} "
                f"for secret '{name}'."
            )
        payload = response.json().get("payload")
        if not isinstance(payload, dict):
            return None
        encoded = payload.get("data")
        if not isinstance(encoded, str) or not encoded:
            return None
        decoded = base64.b64decode(encoded).decode("utf-8").strip()
        return decoded or None


class AwsSsmSecretProvider(ApplicationLoggingMixin):
    """Fetches decrypted parameters from AWS SSM Parameter Store via lazy boto3."""

    def __init__(self, region_name: Optional[str] = None) -> None:
        env_region = (
            os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or ""
        ).strip()
        self._region_name = (region_name or env_region).strip() or None
        self._client: Optional[_SsmClient] = None

    def _get_client(self, name: str) -> Optional[_SsmClient]:
        if self._client is not None:
            return self._client
        try:
            boto3 = importlib.import_module("boto3")
        except ImportError:
            self.app_logger.debug(
                "boto3 is not installed; skipping AWS SSM lookup for '%s'.", name
            )
            return None
        client_kwargs = (
            {"region_name": self._region_name} if self._region_name else {}
        )
        self._client = boto3.client("ssm", **client_kwargs)
        return self._client

    def get_secret(self, name: str) -> Optional[str]:
        """Fetch a decrypted SSM parameter; returns None when missing or unavailable."""
        client = self._get_client(name)
        if client is None:
            return None
        try:
            result = client.get_parameter(Name=name, WithDecryption=True)
        except client.exceptions.ParameterNotFound:
            return None
        parameter = result.get("Parameter")
        if not isinstance(parameter, dict):
            return None
        raw = parameter.get("Value")
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
        return cleaned or None


class CloudSecretResolver(ApplicationLoggingMixin):
    """Resolves demo and tenant credentials from GCP SM, AWS SSM, or env vars."""

    _EXCHANGE_SLUGS: dict[str, str] = {
        "CRYPTO_DOT_COM": "crypto-dot-com",
        "CCXT_BINANCE": "binance",
        "CCXT_KRAKEN": "kraken",
        "CCXT_COINBASE": "coinbase",
        "CCXT_BYBIT": "bybit",
        "CCXT_KUCOIN": "kucoin",
        "REVOLUT_X": "revolut-x",
    }

    _EXCHANGE_ENV_KEYS: dict[str, tuple[str, str, Optional[str]]] = {
        "CRYPTO_DOT_COM": (
            "CRYPTO_DOT_COM__API_KEY",
            "CRYPTO_DOT_COM__SECRET_KEY",
            None,
        ),
        "CCXT_BINANCE": (
            "CCXT_PROVIDERS__BINANCE__API_KEY",
            "CCXT_PROVIDERS__BINANCE__SECRET_KEY",
            None,
        ),
        "CCXT_KRAKEN": (
            "CCXT_PROVIDERS__KRAKEN__API_KEY",
            "CCXT_PROVIDERS__KRAKEN__SECRET_KEY",
            None,
        ),
        "CCXT_COINBASE": (
            "CCXT_PROVIDERS__COINBASE__API_KEY",
            "CCXT_PROVIDERS__COINBASE__SECRET_KEY",
            None,
        ),
        "CCXT_BYBIT": (
            "CCXT_PROVIDERS__BYBIT__API_KEY",
            "CCXT_PROVIDERS__BYBIT__SECRET_KEY",
            None,
        ),
        "CCXT_KUCOIN": (
            "CCXT_PROVIDERS__KUCOIN__API_KEY",
            "CCXT_PROVIDERS__KUCOIN__SECRET_KEY",
            None,
        ),
        "REVOLUT_X": (
            "REVOLUT_X__API_KEY",
            "REVOLUT_X__SECRET_KEY",
            "REVOLUT_X__REGION",
        ),
    }

    def __init__(
        self,
        secret_provider: str = "auto",
        tenant_user_id: Optional[str] = None,
        gcp_project_id: Optional[str] = None,
        aws_region: Optional[str] = None,
        backend_overrides: Optional[SecretBackendOverrides] = None,
    ) -> None:
        overrides = backend_overrides or SecretBackendOverrides()
        raw_mode = (secret_provider or "auto").strip().lower()
        self._mode = raw_mode if raw_mode in ("gcp", "aws_ssm", "env", "auto") else "auto"
        raw_tenant = (
            tenant_user_id
            or os.getenv("TENANT_USER_ID")
            or "default"
        ).strip()
        self._tenant_user_id = raw_tenant or "default"
        self._safe_tenant_id = self.sanitize_tenant_id(self._tenant_user_id)
        self._gcp_provider: SecretProvider = (
            overrides.gcp_provider
            or GcpSecretManagerProvider(project_id=gcp_project_id)
        )
        self._aws_provider: SecretProvider = (
            overrides.aws_provider or AwsSsmSecretProvider(region_name=aws_region)
        )
        self._env_provider: SecretProvider = (
            overrides.env_provider or EnvSecretProvider()
        )
        self._has_gcp_hint = bool(
            overrides.gcp_provider is not None
            or gcp_project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
        )
        self._has_aws_hint = bool(
            overrides.aws_provider is not None
            or aws_region
            or os.getenv("AWS_REGION")
            or os.getenv("AWS_DEFAULT_REGION")
        )

    @property
    def tenant_user_id(self) -> str:
        """Return the resolved tenant identifier used for secret names."""
        return self._tenant_user_id

    @classmethod
    def sanitize_tenant_id(cls, tenant_id: str) -> str:
        """Sanitize tenant ID to match GCP Secret Manager naming rules."""
        return _TENANT_SANITIZE_PATTERN.sub("-", tenant_id.strip() or "default")

    def _safe_get(
        self,
        provider: SecretProvider,
        label: str,
        name: str,
    ) -> Optional[str]:
        try:
            return provider.get_secret(name)
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Secret lookup failed in %s for '%s': %s",
                label,
                name,
                type(exc).__name__,
            )
            return None

    def _active_cloud_backends(self) -> list[tuple[str, SecretProvider]]:
        if self._mode == "env":
            return []
        if self._mode == "gcp":
            return [("gcp_secret_manager", self._gcp_provider)]
        if self._mode == "aws_ssm":
            return [("aws_ssm", self._aws_provider)]
        backends: list[tuple[str, SecretProvider]] = []
        if self._has_gcp_hint:
            backends.append(("gcp_secret_manager", self._gcp_provider))
        if self._has_aws_hint:
            backends.append(("aws_ssm", self._aws_provider))
        return backends

    def resolve_uri_or_name(self, ref: str) -> tuple[Optional[str], str]:
        """Resolve an explicit gcp-sm://, aws-ssm://, or env:// reference."""
        clean = ref.strip()
        if clean.startswith("gcp-sm://"):
            name = clean[len("gcp-sm://"):]
            val = self._safe_get(self._gcp_provider, "gcp_secret_manager", name)
            return val, ("gcp_secret_manager" if val else "none")
        if clean.startswith("aws-ssm://"):
            name = clean[len("aws-ssm://"):]
            val = self._safe_get(self._aws_provider, "aws_ssm", name)
            return val, ("aws_ssm" if val else "none")
        if clean.startswith("env://"):
            name = clean[len("env://"):]
            val = self._safe_get(self._env_provider, "env", name)
            return val, ("env" if val else "none")
        for label, provider in self._active_cloud_backends():
            val = self._safe_get(provider, label, clean)
            if val:
                return val, label
        env_val = self._safe_get(self._env_provider, "env", clean)
        return env_val, ("env" if env_val else "none")

    def resolve_gemini_api_key(
        self, override_ref: Optional[str] = None
    ) -> tuple[Optional[str], str]:
        """Resolve Gemini API key from override, GCP SM / AWS SSM, or env fallback."""
        explicit = (
            override_ref or self._env_provider.get_secret("DEMO_GEMINI_API_KEY_SECRET")
        )
        if explicit:
            val, source = self.resolve_uri_or_name(explicit)
            if val:
                return val, source
            self.app_logger.warning(
                "Explicit Gemini secret override '%s' could not be resolved; "
                "falling back to default lookup order.",
                explicit,
            )

        for label, provider in self._active_cloud_backends():
            names = (
                (
                    f"mct-tenant-{self._safe_tenant_id}-gemini-api-key",
                    "mct-demo-gemini-api-key",
                )
                if label == "gcp_secret_manager"
                else (
                    f"/mct/tenants/{self._tenant_user_id}/gemini_api_key",
                    "/mct/demo/gemini_api_key",
                )
            )
            for name in names:
                val = self._safe_get(provider, label, name)
                if val:
                    return val, label

        for env_name in ("LLM_PROVIDER__GEMINI__API_KEY", "GEMINI_API_KEY"):
            val = self._safe_get(self._env_provider, "env", env_name)
            if val:
                return val, "env"
        return None, "none"

    def resolve_exchange_credentials(self, provider: str) -> ExchangeSecretBundle:
        """Resolve exchange credentials (JSON bundle, split keys, or env fallback)."""
        normalized = provider.strip().upper()
        slug = self._EXCHANGE_SLUGS.get(normalized)
        if slug:
            for label, backend in self._active_cloud_backends():
                bundle = self._resolve_exchange_from_cloud(
                    label=label,
                    backend=backend,
                    slug=slug,
                )
                if bundle.has_any:
                    return bundle

        env_keys = self._EXCHANGE_ENV_KEYS.get(normalized)
        if env_keys is None:
            return ExchangeSecretBundle()
        api_env, secret_env, region_env = env_keys
        api_key = self._safe_get(self._env_provider, "env", api_env)
        secret_key = self._safe_get(self._env_provider, "env", secret_env)
        extra: dict[str, str] = {}
        if region_env:
            region = self._safe_get(self._env_provider, "env", region_env)
            if region:
                extra["region"] = region.upper()
        if api_key or secret_key:
            return ExchangeSecretBundle(
                api_key=api_key,
                secret_key=secret_key,
                extra_config=extra,
                source="env",
            )
        return ExchangeSecretBundle()

    def _resolve_exchange_from_cloud(
        self,
        label: str,
        backend: SecretProvider,
        slug: str,
    ) -> ExchangeSecretBundle:
        if label == "gcp_secret_manager":
            bundle_names = (
                f"mct-tenant-{self._safe_tenant_id}-exchange-{slug}",
                f"mct-demo-exchange-{slug}",
            )
            split_pairs = (
                (
                    f"mct-tenant-{self._safe_tenant_id}-exchange-{slug}-api-key",
                    f"mct-tenant-{self._safe_tenant_id}-exchange-{slug}-secret-key",
                ),
            )
        else:
            bundle_names = (
                f"/mct/tenants/{self._tenant_user_id}/exchanges/{slug}",
                f"/mct/demo/exchanges/{slug}",
            )
            split_pairs = (
                (
                    f"/mct/tenants/{self._tenant_user_id}/exchanges/{slug}/api_key",
                    f"/mct/tenants/{self._tenant_user_id}/exchanges/{slug}/secret_key",
                ),
            )

        for name in bundle_names:
            raw = self._safe_get(backend, label, name)
            if not raw:
                continue
            parsed = self._parse_exchange_json(raw, source=label)
            if parsed is not None and parsed.has_any:
                return parsed

        for api_name, secret_name in split_pairs:
            api_key = self._safe_get(backend, label, api_name)
            secret_key = self._safe_get(backend, label, secret_name)
            if api_key or secret_key:
                return ExchangeSecretBundle(
                    api_key=api_key,
                    secret_key=secret_key,
                    source=label,
                )
        return ExchangeSecretBundle()

    def _parse_exchange_json(
        self,
        raw: str,
        source: str,
    ) -> Optional[ExchangeSecretBundle]:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            self.app_logger.warning(
                "Exchange secret from %s is not valid JSON; skipping bundle.",
                source,
            )
            return None
        if not isinstance(data, dict):
            return None
        raw_api = data.get("api_key")
        raw_secret = data.get("secret_key")
        raw_extra = data.get("extra_config")
        api_key = str(raw_api).strip() if isinstance(raw_api, str) and raw_api.strip() else None
        secret_key = (
            str(raw_secret).strip()
            if isinstance(raw_secret, str) and raw_secret.strip()
            else None
        )
        extra_config: dict[str, str] = {}
        if isinstance(raw_extra, dict):
            for key, value in raw_extra.items():
                if isinstance(key, str) and value is not None:
                    extra_config[key] = str(value).strip()
        return ExchangeSecretBundle(
            api_key=api_key,
            secret_key=secret_key,
            extra_config=extra_config,
            source=source,
        )
