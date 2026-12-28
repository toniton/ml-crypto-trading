from __future__ import annotations

import base64
import json
import sys
import types
from typing import Optional
from unittest.mock import MagicMock

import pytest

from src.security.secret_resolver import (
    AwsSsmSecretProvider,
    CloudSecretResolver,
    GcpSecretManagerProvider,
    SecretBackendOverrides,
)


def _install_fake_google_auth(
    monkeypatch: pytest.MonkeyPatch,
    default_fn: object,
    request_cls: type = MagicMock,
) -> None:
    google_pkg = types.ModuleType("google")
    google_auth = types.ModuleType("google.auth")
    google_auth.default = default_fn  # type: ignore[attr-defined]
    transport_pkg = types.ModuleType("google.auth.transport")
    transport_requests = types.ModuleType("google.auth.transport.requests")
    transport_requests.Request = request_cls  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.auth", google_auth)
    monkeypatch.setitem(sys.modules, "google.auth.transport", transport_pkg)
    monkeypatch.setitem(
        sys.modules, "google.auth.transport.requests", transport_requests
    )


class _DictSecretProvider:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get_secret(self, name: str) -> Optional[str]:
        return self._values.get(name)


class TestGcpSecretManagerProvider:
    def test_fetches_and_decodes_secret_from_rest_api(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        creds = MagicMock()
        creds.token = "fake-oauth-token"
        creds.valid = True
        _install_fake_google_auth(
            monkeypatch, lambda scopes: (creds, "detected-proj")
        )
        encoded = base64.b64encode(b"my-gemini-key\n").decode("utf-8")
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"payload": {"data": encoded}}
        get_mock = MagicMock(return_value=response)
        monkeypatch.setattr("src.security.secret_resolver.requests.get", get_mock)

        provider = GcpSecretManagerProvider(project_id="my-gcp-project")
        assert provider.get_secret("mct-demo-gemini-api-key") == "my-gemini-key"
        called_url = get_mock.call_args.args[0]
        assert (
            called_url
            == "https://secretmanager.googleapis.com/v1/"
            "projects/my-gcp-project/secrets/mct-demo-gemini-api-key/versions/latest:access"
        )

    def test_caches_adc_credentials_and_refreshes_when_invalid(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        creds = MagicMock()
        creds.token = "cached-token"
        creds.valid = False
        default_mock = MagicMock(return_value=(creds, "detected-proj"))
        _install_fake_google_auth(monkeypatch, default_mock)

        def _mark_valid(_request: object) -> None:
            creds.valid = True
            creds.token = "fresh-token"

        creds.refresh.side_effect = _mark_valid

        encoded = base64.b64encode(b"val").decode("utf-8")
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"payload": {"data": encoded}}
        monkeypatch.setattr(
            "src.security.secret_resolver.requests.get", lambda *_a, **_kw: response
        )

        provider = GcpSecretManagerProvider(project_id="proj")
        assert provider.get_secret("s1") == "val"
        assert provider.get_secret("s2") == "val"
        assert default_mock.call_count == 1
        assert creds.refresh.call_count == 1

        # Token expires -> refresh once more without calling google.auth.default again
        creds.valid = False
        assert provider.get_secret("s3") == "val"
        assert default_mock.call_count == 1
        assert creds.refresh.call_count == 2

    def test_returns_none_on_404_and_sanitizes_http_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        creds = MagicMock()
        creds.token = "super-secret-bearer-token"
        creds.valid = True
        _install_fake_google_auth(monkeypatch, lambda scopes: (creds, "proj"))
        not_found = MagicMock()
        not_found.status_code = 404
        monkeypatch.setattr(
            "src.security.secret_resolver.requests.get", lambda *_a, **_kw: not_found
        )

        provider = GcpSecretManagerProvider(project_id="proj")
        assert provider.get_secret("missing-secret") is None

        server_err = MagicMock()
        server_err.status_code = 500
        monkeypatch.setattr(
            "src.security.secret_resolver.requests.get", lambda *_a, **_kw: server_err
        )
        with pytest.raises(RuntimeError, match="HTTP 500") as exc_info:
            provider.get_secret("broken-secret")
        assert "super-secret-bearer-token" not in str(exc_info.value)


class TestAwsSsmSecretProvider:
    def test_reads_decrypted_parameter_and_handles_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _ParamNotFound(Exception):
            pass

        client = MagicMock()
        client.exceptions.ParameterNotFound = _ParamNotFound
        client.get_parameter.side_effect = [
            {"Parameter": {"Value": " ssm-secret-value "}},
            _ParamNotFound("missing"),
        ]
        client_factory = MagicMock(return_value=client)
        fake_boto3 = types.SimpleNamespace(client=client_factory)
        monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

        provider = AwsSsmSecretProvider(region_name="eu-west-1")
        assert provider.get_secret("/mct/tenants/demo/gemini_api_key") == "ssm-secret-value"
        assert provider.get_secret("/mct/tenants/demo/missing") is None
        assert client_factory.call_count == 1


class TestCloudSecretResolver:
    def test_resolves_gemini_key_with_tenant_demo_and_env_precedence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DEMO_GEMINI_API_KEY_SECRET", raising=False)
        gcp = _DictSecretProvider(
            {
                "mct-tenant-demo_user-gemini-api-key": "tenant-gcp-key",
                "mct-demo-gemini-api-key": "shared-demo-key",
            }
        )
        env = _DictSecretProvider({"GEMINI_API_KEY": "env-key"})

        resolver = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo.user",
            backend_overrides=SecretBackendOverrides(
                gcp_provider=gcp,
                env_provider=env,
            ),
        )
        key, source = resolver.resolve_gemini_api_key()
        assert key == "shared-demo-key"
        assert source == "gcp_secret_manager"

        resolver_match = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo_user",
            backend_overrides=SecretBackendOverrides(
                gcp_provider=gcp,
                env_provider=env,
            ),
        )
        assert resolver_match.resolve_gemini_api_key() == (
            "tenant-gcp-key",
            "gcp_secret_manager",
        )

        explicit_key, explicit_src = resolver.resolve_gemini_api_key(
            override_ref="env://GEMINI_API_KEY"
        )
        assert explicit_key == "env-key"
        assert explicit_src == "env"

    def test_warns_when_explicit_override_misses_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        resolver = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo",
            backend_overrides=SecretBackendOverrides(
                gcp_provider=_DictSecretProvider(
                    {"mct-demo-gemini-api-key": "fallback-key"}
                ),
                env_provider=_DictSecretProvider({}),
            ),
        )
        warnings: list[str] = []
        monkeypatch.setattr(
            resolver.app_logger,
            "warning",
            lambda msg, *args: warnings.append(msg % args if args else msg),
        )
        key, source = resolver.resolve_gemini_api_key(
            override_ref="gcp-sm://does-not-exist"
        )
        assert (key, source) == ("fallback-key", "gcp_secret_manager")
        assert any("does-not-exist" in msg for msg in warnings)

    def test_resolves_exchange_json_bundle_and_split_keys(self) -> None:
        payload = json.dumps(
            {
                "api_key": "rev-api",
                "secret_key": "rev-secret",
                "extra_config": {"region": "EEA"},
            }
        )
        gcp = _DictSecretProvider(
            {
                "mct-tenant-demo-exchange-crypto-dot-com": json.dumps(
                    {"api_key": "cdc-key", "secret_key": "cdc-sec"}
                ),
                "mct-tenant-demo-exchange-binance-api-key": "bin-key",
                "mct-tenant-demo-exchange-binance-secret-key": "bin-sec",
                "mct-tenant-demo-exchange-revolut-x": payload,
            }
        )
        resolver = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo",
            backend_overrides=SecretBackendOverrides(
                gcp_provider=gcp,
                env_provider=_DictSecretProvider({}),
            ),
        )

        cdc = resolver.resolve_exchange_credentials("CRYPTO_DOT_COM")
        assert cdc.api_key == "cdc-key"
        assert cdc.secret_key == "cdc-sec"
        assert cdc.source == "gcp_secret_manager"

        binance = resolver.resolve_exchange_credentials("CCXT_BINANCE")
        assert binance.api_key == "bin-key"
        assert binance.secret_key == "bin-sec"

        rev = resolver.resolve_exchange_credentials("REVOLUT_X")
        assert rev.extra_config == {"region": "EEA"}
