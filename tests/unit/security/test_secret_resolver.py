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
        monkeypatch.setattr(
            "src.security.secret_resolver.google.auth.default",
            lambda scopes: (creds, "detected-proj"),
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

    def test_returns_none_on_404_and_sanitizes_http_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        creds = MagicMock()
        creds.token = "super-secret-bearer-token"
        monkeypatch.setattr(
            "src.security.secret_resolver.google.auth.default",
            lambda scopes: (creds, "proj"),
        )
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
        fake_boto3 = types.SimpleNamespace(client=lambda *_a, **_kw: client)
        monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

        provider = AwsSsmSecretProvider(region_name="eu-west-1")
        assert provider.get_secret("/mct/tenants/demo/gemini_api_key") == "ssm-secret-value"
        assert provider.get_secret("/mct/tenants/demo/missing") is None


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
            gcp_provider=gcp,
            env_provider=env,
        )
        key, source = resolver.resolve_gemini_api_key()
        assert key == "shared-demo-key"
        assert source == "gcp_secret_manager"

        resolver_match = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo_user",
            gcp_provider=gcp,
            env_provider=env,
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
            gcp_provider=gcp,
            env_provider=_DictSecretProvider({}),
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
