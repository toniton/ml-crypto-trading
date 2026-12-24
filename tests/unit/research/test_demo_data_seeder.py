from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
import json
import sys
from typing import Any, Optional

from cryptography.fernet import Fernet
import pytest

from api.interfaces.research import DriftCategory
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult
from src.backtest.domain.session import BacktestSession
from src.configuration.application_config import ApplicationConfig
from src.configuration.llm_config import LlmConfig, LlmModelConfig, LlmProvider
from src.configuration.trading_config import TradingConfig
from src.database.repositories.mappers.backtest_db_vs_entity_mapper import (
    BacktestDBVSEntityMapper,
)
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_exchange_credential_repository import (
    PostgresExchangeCredentialRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_llm_credential_repository import (
    PostgresLlmCredentialRepository,
)
from src.database.repositories.providers.postgres_llm_token_budget_repository import (
    PostgresLlmTokenBudgetRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.database.repositories.providers.postgres_walk_forward_repository import (
    PostgresWalkForwardRepository,
)
from src.entities.exchange_credential import ExchangeCredential
from src.entities.llm_credential import LlmCredential
from src.entities.llm_token_budget import LlmTokenBudget
from src.security.credential_cipher import CredentialCipher
from src.security.secret_resolver import CloudSecretResolver
from src.server.services.demo_data_seeder import DemoDataSeeder
from src.server.services.research_report_service import ResearchReportService
from src.vcs.core.hashing import Hashing
from src.vcs.core.serializer import Serializer
from src.vcs.domain import Commit
from src.vcs.domain.exceptions import VcsError


class _FakeBacktestRepo:
    def __init__(self) -> None:
        self.sessions: dict[str, BacktestSession] = {}
        self.daos: dict[str, Any] = {}

    def save_session(self, session: BacktestSession) -> None:
        self.sessions[session.id] = session

    def save_result(
        self, result: BacktestResult, metrics: Optional[dict[str, Any]] = None
    ) -> None:
        self.daos[result.session_id] = BacktestDBVSEntityMapper.result_to_dao(
            result, metrics
        )

    def get_result(self, session_id: str) -> Optional[BacktestResult]:
        dao = self.daos.get(session_id)
        return BacktestDBVSEntityMapper.dao_to_result(dao) if dao else None

    def list_sessions(self, limit: int = 50) -> list[BacktestSession]:
        return list(self.sessions.values())[:limit]


class _FakeExperimentRepo:
    def __init__(self) -> None:
        self.experiments: dict[str, dict[str, Any]] = {}

    def save_experiment(self, **kwargs: Any) -> None:
        self.experiments[kwargs["experiment_id"]] = dict(kwargs)

    def get_experiment(self, experiment_id: str) -> Optional[dict[str, Any]]:
        return self.experiments.get(experiment_id)

    def list_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.experiments.values())[:limit]


class _FakeWalkForwardRepo:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}

    def save_run(self, **kwargs: Any) -> None:
        self.runs[kwargs["run_id"]] = dict(kwargs)


class _FakeTradeRepo:
    def __init__(self) -> None:
        self.trades: dict[str, Trade] = {}

    def upsert(self, trade: Trade) -> None:
        self.trades[trade.trade_id] = trade

    def get_recent_by_ticker_symbol(
        self, ticker_symbol: str, limit: int
    ) -> list[Trade]:
        matched = [t for t in self.trades.values() if t.ticker_symbol == ticker_symbol]
        matched.sort(key=lambda t: t.exit_timestamp, reverse=True)
        return matched[:limit]


class _FakeExchangeCredentialRepo:
    def __init__(self) -> None:
        self.credentials: dict[str, ExchangeCredential] = {}

    def save_credential(
        self,
        provider: str,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        extra_config: Optional[dict[str, Any]] = None,
    ) -> ExchangeCredential:
        cred = ExchangeCredential(
            provider=provider,
            api_key=api_key,
            secret_key=secret_key,
            extra_config=dict(extra_config or {}),
        )
        self.credentials[provider] = cred
        return cred


class _FakeLlmCredentialRepo:
    def __init__(self) -> None:
        self.credentials: dict[str, LlmCredential] = {}

    def save_credential(
        self,
        model_id: str,
        provider: str,
        api_key: Optional[str] = None,
        api_base_url: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> LlmCredential:
        if is_active:
            for key, existing in list(self.credentials.items()):
                self.credentials[key] = existing.model_copy(
                    update={"is_active": False}
                )
        cred = LlmCredential(
            model_id=model_id,
            provider=provider,
            api_key=api_key,
            api_base_url=api_base_url,
            is_active=bool(is_active),
        )
        self.credentials[model_id] = cred
        return cred


class _FakeLlmBudgetRepo:
    def __init__(self) -> None:
        self.budgets: dict[str, LlmTokenBudget] = {}

    def get_by_model_id(self, model_id: str) -> Optional[LlmTokenBudget]:
        return self.budgets.get(model_id)

    def save_budget(self, budget: LlmTokenBudget) -> LlmTokenBudget:
        self.budgets[budget.model_id] = budget
        return budget


class _FakeDbManager:
    def __init__(self) -> None:
        self.bt_repo = _FakeBacktestRepo()
        self.exp_repo = _FakeExperimentRepo()
        self.wf_repo = _FakeWalkForwardRepo()
        self.trade_repo = _FakeTradeRepo()
        self.exchange_cred_repo = _FakeExchangeCredentialRepo()
        self.llm_cred_repo = _FakeLlmCredentialRepo()
        self.llm_budget_repo = _FakeLlmBudgetRepo()
        self._repos = {
            PostgresBacktestRepository: self.bt_repo,
            PostgresExperimentRepository: self.exp_repo,
            PostgresWalkForwardRepository: self.wf_repo,
            PostgresTradeRepository: self.trade_repo,
            PostgresExchangeCredentialRepository: self.exchange_cred_repo,
            PostgresLlmCredentialRepository: self.llm_cred_repo,
            PostgresLlmTokenBudgetRepository: self.llm_budget_repo,
        }

    @contextmanager
    def get_unit_of_work(self):
        class _Uow:
            def __init__(self, repos: dict[Any, Any]) -> None:
                self._repos = repos

            def get_repository(self, repo_cls: Any) -> Any:
                return self._repos[repo_cls]

        yield _Uow(self._repos)


class _FakeVcsService:
    def __init__(self) -> None:
        self.commits: dict[str, Commit] = {}
        self.blobs: dict[str, dict[str, Any]] = {}
        self.head_hash: Optional[str] = None

    def resolve_commit_hash(self, _ref: str) -> str:
        if not self.head_hash:
            raise VcsError("HEAD not found")
        return self.head_hash

    def head(self, _ref: str = "HEAD") -> Commit:
        if not self.head_hash:
            raise VcsError("HEAD not found")
        return self.commits[self.head_hash]

    def checkout(self, commit_hash_or_ref: str) -> dict[str, Any]:
        commit_hash = (
            self.head_hash if commit_hash_or_ref == "HEAD" else commit_hash_or_ref
        )
        assert commit_hash is not None
        return self.blobs[self.commits[commit_hash].blob_hash]

    def commit(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        content: Any,
        author: str,
        message: str,
        ref: str = "HEAD",
        metadata: Optional[dict[str, Any]] = None,
        timestamp: Optional[datetime] = None,
    ) -> Commit:
        _ = ref
        canonical = Serializer.to_canonical_dict(content)
        blob_hash = Hashing.compute_blob_hash(canonical)
        self.blobs[blob_hash] = canonical
        ts = timestamp or datetime.now()
        commit_hash = Hashing.compute_commit_hash(
            blob_hash=blob_hash,
            parent_hash=self.head_hash,
            author=author,
            message=message,
            metadata=metadata or {},
            timestamp=ts,
        )
        commit_obj = Commit(
            hash=commit_hash,
            blob_hash=blob_hash,
            parent_hash=self.head_hash,
            author=author,
            message=message,
            metadata=metadata or {},
            created_at=ts,
        )
        self.commits[commit_hash] = commit_obj
        self.head_hash = commit_hash
        return commit_obj


class _DictSecretProvider:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get_secret(self, name: str) -> Optional[str]:
        return self._values.get(name)


def _demo_llm_config() -> LlmConfig:
    return LlmConfig(
        models=[
            LlmModelConfig(
                id="gemini-3-flash",
                name="Google Gemini 3 Flash",
                provider=LlmProvider.GEMINI,
                model_name="gemini-3-flash-preview",
                default=False,
            )
        ]
    )


class TestDemoDataSeeder:
    def test_application_config_rejects_seed_demo_data_outside_simulated_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["main.py"])
        with pytest.raises(ValueError, match="simulated=true"):
            ApplicationConfig.model_validate(
                {
                    "assets-conf": "trading-config.yaml",
                    "simulated": False,
                    "seed_demo_data": True,
                }
            )

        valid = ApplicationConfig.model_validate(
            {
                "assets-conf": "trading-config.yaml",
                "simulated": True,
                "seed_demo_data": True,
                "secret_provider": "gcp",
                "gcp_project_id": "rio-demo-proj",
                "demo_llm_model_id": "gemini-3-flash",
            }
        )
        assert valid.seed_demo_data is True
        assert valid.secret_provider == "gcp"
        assert valid.gcp_project_id == "rio-demo-proj"
        assert valid.demo_llm_model_id == "gemini-3-flash"

    def test_seeding_is_deterministic_across_fresh_deploys(self) -> None:
        db_a, vcs_a = _FakeDbManager(), _FakeVcsService()
        db_b, vcs_b = _FakeDbManager(), _FakeVcsService()
        empty_resolver = CloudSecretResolver(
            secret_provider="env", env_provider=_DictSecretProvider({})
        )

        summary_a = DemoDataSeeder(
            db_manager=db_a,
            vcs_service=vcs_a,
            secret_resolver=empty_resolver,
            llm_config=_demo_llm_config(),
            seed=42,
        ).seed_if_needed()
        summary_b = DemoDataSeeder(
            db_manager=db_b,
            vcs_service=vcs_b,
            secret_resolver=empty_resolver,
            llm_config=_demo_llm_config(),
            seed=42,
        ).seed_if_needed()

        assert summary_a.commit_hashes == summary_b.commit_hashes
        assert set(db_a.exp_repo.experiments.keys()) == set(
            db_b.exp_repo.experiments.keys()
        )
        assert set(db_a.trade_repo.trades.keys()) == set(db_b.trade_repo.trades.keys())

        head_cfg = TradingConfig.model_validate(vcs_a.checkout("HEAD"))
        exchanges_by_symbol = {
            asset.ticker_symbol: asset.exchange.value for asset in head_cfg.assets
        }
        assert exchanges_by_symbol == {
            "BTC_USD": "CRYPTO_DOT_COM",
            "SOL_USD": "CCXT_BINANCE",
        }

    def test_syncs_cloud_secrets_encrypts_exchanges_and_rotates_on_redeploy(self) -> None:
        db = _FakeDbManager()
        vcs = _FakeVcsService()
        cipher = CredentialCipher(Fernet.generate_key().decode("utf-8"))
        secrets_v1 = {
            "mct-tenant-demo-gemini-api-key": "gem-key-v1",
            "mct-tenant-demo-exchange-crypto-dot-com": json.dumps(
                {"api_key": "cdc-api-v1", "secret_key": "cdc-sec-v1"}
            ),
            "mct-tenant-demo-exchange-binance": json.dumps(
                {"api_key": "bin-api-v1", "secret_key": "bin-sec-v1"}
            ),
        }
        resolver_v1 = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo",
            gcp_provider=_DictSecretProvider(secrets_v1),
            env_provider=_DictSecretProvider({}),
        )

        first = DemoDataSeeder(
            db_manager=db,
            vcs_service=vcs,
            secret_resolver=resolver_v1,
            llm_config=_demo_llm_config(),
            credential_cipher=cipher,
        ).seed_if_needed()

        assert first.seeded_assets == ["BTC_USD", "SOL_USD"]
        assert first.configured_exchanges == ["CRYPTO_DOT_COM", "CCXT_BINANCE"]
        assert first.active_llm_model_id == "gemini-3-flash"
        assert first.llm_credential_source == "gcp_secret_manager"

        cdc_cred = db.exchange_cred_repo.credentials["CRYPTO_DOT_COM"]
        assert cdc_cred.api_key is not None
        assert cdc_cred.api_key.startswith(CredentialCipher.ENCRYPTED_PREFIX)
        assert cipher.decrypt(cdc_cred.api_key) == "cdc-api-v1"
        assert cipher.decrypt(cdc_cred.secret_key) == "cdc-sec-v1"

        llm_cred = db.llm_cred_repo.credentials["gemini-3-flash"]
        assert llm_cred.is_active is True
        assert llm_cred.provider == "gemini"
        assert llm_cred.api_key == "gem-key-v1"

        budget = db.llm_budget_repo.budgets["gemini-3-flash"]
        assert budget.policy_mode == "enforced"
        assert budget.daily_cost_limit == Decimal("2.00")

        # Redeploy with rotated GCP secrets skips research artifacts but updates creds
        secrets_v2 = dict(secrets_v1)
        secrets_v2["mct-tenant-demo-gemini-api-key"] = "gem-key-v2"
        resolver_v2 = CloudSecretResolver(
            secret_provider="gcp",
            tenant_user_id="demo",
            gcp_provider=_DictSecretProvider(secrets_v2),
            env_provider=_DictSecretProvider({}),
        )
        second = DemoDataSeeder(
            db_manager=db,
            vcs_service=vcs,
            secret_resolver=resolver_v2,
            llm_config=_demo_llm_config(),
            credential_cipher=cipher,
        ).seed_if_needed()

        assert second.seeded_assets == []
        assert second.skipped_assets == ["BTC_USD", "SOL_USD"]
        assert db.llm_cred_repo.credentials["gemini-3-flash"].api_key == "gem-key-v2"

    def test_seeded_data_powers_full_research_reports(self) -> None:
        db = _FakeDbManager()
        vcs = _FakeVcsService()
        DemoDataSeeder(
            db_manager=db,
            vcs_service=vcs,
            secret_resolver=CloudSecretResolver(
                secret_provider="env", env_provider=_DictSecretProvider({})
            ),
            llm_config=_demo_llm_config(),
            seed=42,
        ).seed_if_needed()

        report_service = ResearchReportService(db_manager=db, vcs_service=vcs)
        btc = report_service.build_report("BTC_USD")
        sol = report_service.build_report("SOL_USD")

        assert btc.statistical_validation.selected_candidate_id == "cand_regime_filtered"
        assert btc.statistical_validation.inference is not None
        assert btc.statistical_validation.inference.periods_per_year > 8000.0
        assert btc.statistical_validation.pbo.available is True
        assert "circular signal-shift" in btc.statistical_validation.placebo.note
        assert btc.robustness is not None
        assert btc.robustness.break_even_cost_multiplier is not None
        assert btc.capacity is not None
        assert btc.drift_classification is not None
        btc_ret_dist = next(
            d
            for d in btc.drift_classification.distributions
            if d.metric == "trade_return_pct"
        )
        assert btc_ret_dist.live_p50 is not None
        assert abs(btc_ret_dist.live_p50) < 20.0

        assert sol.statistical_validation.pbo.available is True
        assert sol.robustness is not None
        assert sol.robustness.regime_concentration_pct is not None
        assert sol.robustness.regime_concentration_pct >= 80.0
        assert sol.capacity is not None
        assert sol.capacity.tiers[-1].fill_rate_pct < btc.capacity.tiers[-1].fill_rate_pct
        assert sol.drift_classification is not None
        sol_categories = set(sol.drift_classification.categories)
        assert DriftCategory.CONFIG_DRIFT in sol_categories
        assert DriftCategory.CAPACITY_DRIFT in sol_categories
        assert sol.outstanding_requirements
