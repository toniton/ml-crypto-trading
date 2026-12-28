from __future__ import annotations

import hashlib
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

import numpy as np
from dotenv import dotenv_values

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
    ExecutionConfiguration,
)
from api.interfaces.market_data import MarketData
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.backtest.domain.session import BacktestSession
from src.configuration.llm_config import LlmConfig, LlmProvider
from src.configuration.trading_config import TradingConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.execution_status import ExecutionStatus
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
from src.database.tenant_context import TenantContext
from src.entities.llm_token_budget import LlmTokenBudget
from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.security.credential_cipher import CredentialCipher
from src.security.secret_resolver import CloudSecretResolver
from src.vcs.application.service import VCSService
from src.vcs.core.serializer import Serializer
from src.vcs.domain import Commit
from src.vcs.domain.exceptions import VcsError


@dataclass(frozen=True)
class DemoSeedOptions:
    """Optional configuration controlling demo seeding behavior."""

    credential_cipher: Optional[CredentialCipher] = None
    gemini_model_id: str = "gemini-3-flash"
    seed: int = 42
    tenant_user_id: Optional[str] = None


@dataclass(frozen=True)
class DemoSeedSummary:
    """Sanitized summary returned after running DemoDataSeeder."""

    seeded_assets: list[str]
    skipped_assets: list[str]
    commit_hashes: dict[str, str]
    configured_exchanges: list[str]
    active_llm_model_id: Optional[str]
    llm_credential_source: str
    seed_version: str


@dataclass(frozen=True)
class _AssetSeedSpec:
    ticker_symbol: str
    experiment_id: str
    experiment_name: str
    walk_forward_id: str
    base_price: float
    bar_notional_volume: float
    bar_step_amp: float
    candidate_ids: tuple[str, ...]
    winner_id: str
    regimes: tuple[str, ...]
    live_regimes: tuple[str, ...]
    fee_rate: float
    slippage_base: float
    correlate_live_slippage: bool
    use_diverged_commit: bool


class DemoDataSeeder(ApplicationLoggingMixin):
    """Seeds deterministic demo config, exchanges, Gemini AI, and research data."""

    SEED_VERSION = "demo-v1"
    BAR_COUNT = 240
    BASE_TIMESTAMP = 1_735_689_600  # 2025-01-01T00:00:00Z
    HOUR_SECONDS = 3600
    VALIDATED_COMMIT_DT = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    HEAD_COMMIT_DT = datetime(2025, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
    INITIAL_BALANCE = Decimal("10000.0")
    BTC_EXPERIMENT_ID = "demo_exp_btc_usd"
    SOL_EXPERIMENT_ID = "demo_exp_sol_usd"
    DEFAULT_GEMINI_MODEL_ID = "gemini-3-flash"
    DEFAULT_DAILY_COST_LIMIT = Decimal("2.00")
    DEFAULT_MONTHLY_COST_LIMIT = Decimal("25.00")
    DEMO_EXCHANGES = ("CRYPTO_DOT_COM", "CCXT_BINANCE", "REVOLUT_X")
    DYNAMIC_QUANTITY_FORMULA = (
        "max(min_qty, min((equity * risk_pct / close) * confidence "
        "* (1.5 if rsi(14) > 60 else 1) * (1.5 if pnl > 0 else 0.5), "
        "equity * 0.1 / close))"
    )

    def __init__(
        self,
        db_manager: DatabaseManager,
        vcs_service: VCSService,
        secret_resolver: Optional[CloudSecretResolver] = None,
        llm_config: Optional[LlmConfig] = None,
        options: Optional[DemoSeedOptions] = None,
    ) -> None:
        opts = options or DemoSeedOptions()
        self._db_manager = db_manager
        self._vcs = vcs_service
        self._secret_resolver = secret_resolver or CloudSecretResolver()
        self._llm_config = llm_config or LlmConfig()
        self._cipher = opts.credential_cipher or self._build_default_cipher()
        self._gemini_model_id = (
            opts.gemini_model_id.strip()
            if opts.gemini_model_id
            else self.DEFAULT_GEMINI_MODEL_ID
        )
        self._seed = int(opts.seed)
        raw_tenant = (
            opts.tenant_user_id
            or self._secret_resolver.tenant_user_id
            or TenantContext.get_current_tenant_id()
        ).strip()
        self._tenant_id = raw_tenant or TenantContext.DEFAULT_TENANT_ID
        self._id_prefix = (
            ""
            if self._tenant_id == TenantContext.DEFAULT_TENANT_ID
            else (
                f"t_{hashlib.sha256(self._tenant_id.encode('utf-8')).hexdigest()[:8]}_"
            )
        )

    @staticmethod
    def _build_default_cipher() -> CredentialCipher:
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

    def _scoped_id(self, base_id: str) -> str:
        return f"{self._id_prefix}{base_id}"

    def seed_if_needed(self, force: bool = False) -> DemoSeedSummary:
        """Seed deterministic demo VCS config, credentials, AI model, and research data."""
        validated_commit, head_commit = self._ensure_demo_commits(force=force)
        configured_exchanges = self._sync_exchange_credentials()
        active_model_id, llm_source = self._sync_gemini_model_and_budget(force=force)

        seeded: list[str] = []
        skipped: list[str] = []
        commit_hashes: dict[str, str] = {}
        for idx, spec in enumerate(self._build_asset_specs()):
            base_commit = validated_commit if spec.use_diverged_commit else head_commit
            commit_hashes[spec.ticker_symbol] = base_commit
            if not force and self._experiment_matches_version(spec.experiment_id):
                skipped.append(spec.ticker_symbol)
                continue
            asset_rng = np.random.default_rng([self._seed, idx])
            self._seed_asset(spec=spec, base_commit=base_commit, rng=asset_rng)
            seeded.append(spec.ticker_symbol)

        return DemoSeedSummary(
            seeded_assets=seeded,
            skipped_assets=skipped,
            commit_hashes=commit_hashes,
            configured_exchanges=configured_exchanges,
            active_llm_model_id=active_model_id,
            llm_credential_source=llm_source,
            seed_version=self.SEED_VERSION,
        )

    def _build_asset_specs(self) -> tuple[_AssetSeedSpec, ...]:
        return (
            _AssetSeedSpec(
                ticker_symbol="BTC_USD",
                experiment_id=self._scoped_id(self.BTC_EXPERIMENT_ID),
                experiment_name="Demo BTC_USD Research Suite",
                walk_forward_id=self._scoped_id("demo_wf_btc_usd"),
                base_price=95_000.0,
                bar_notional_volume=25_000_000.0,
                bar_step_amp=0.008,
                candidate_ids=(
                    "cand_current",
                    "cand_equal_weight",
                    "cand_random_control_42",
                    "cand_momentum_tuned",
                    "cand_regime_filtered",
                    "cand_tight_quorum",
                ),
                winner_id="cand_regime_filtered",
                regimes=("TRENDING_UP", "RANGING", "HIGH_VOLATILITY"),
                live_regimes=("TRENDING_UP", "RANGING", "HIGH_VOLATILITY"),
                fee_rate=0.0005,
                slippage_base=0.6,
                correlate_live_slippage=False,
                use_diverged_commit=False,
            ),
            _AssetSeedSpec(
                ticker_symbol="SOL_USD",
                experiment_id=self._scoped_id(self.SOL_EXPERIMENT_ID),
                experiment_name="Demo SOL_USD Overfit Warning Suite",
                walk_forward_id=self._scoped_id("demo_wf_sol_usd"),
                base_price=180.0,
                bar_notional_volume=120_000.0,
                bar_step_amp=0.018,
                candidate_ids=(
                    "cand_current",
                    "cand_equal_weight",
                    "cand_random_control_42",
                    "cand_fast_rsi_1",
                    "cand_fast_rsi_2",
                    "cand_fast_rsi_3",
                    "cand_fast_rsi_4",
                    "cand_fast_rsi_5",
                ),
                winner_id="cand_fast_rsi_3",
                regimes=("TRENDING_UP",),
                live_regimes=("HIGH_VOLATILITY", "RANGING"),
                fee_rate=0.0020,
                slippage_base=2.5,
                correlate_live_slippage=True,
                use_diverged_commit=True,
            ),
        )

    @classmethod
    def _build_demo_trading_config(cls, sol_buy_consensus: float) -> TradingConfig:
        raw_config = {
            "assets": [
                {
                    "name": "Bitcoin (Crypto.com)",
                    "base_ticker_symbol": "BTC",
                    "quote_ticker_symbol": "USD",
                    "exchange": "CRYPTO_DOT_COM",
                    "min_quantity": 0.00005,
                    "quote_decimals": 2,
                    "quantity_decimals": 5,
                    "candles_timeframe": "HOUR1",
                    "schedule": 2,
                    "guard_config": {
                        "max_drawdown_period": 8,
                        "max_drawdown_percentage": 0.60,
                        "cooldown_timeout": 5,
                    },
                    "strategies": [
                        {
                            "name": "HammerAccumulationStrategy",
                            "type": "STATIC",
                            "class_name": "HammerAccumulationStrategy",
                            "action": "BUY",
                        },
                        {
                            "name": "RsiOversoldBuy",
                            "type": "DYNAMIC",
                            "action": "BUY",
                            "expression": "rsi(14) < 30",
                        },
                        {
                            "name": "RsiOverboughtSell",
                            "type": "DYNAMIC",
                            "action": "SELL",
                        },
                        {
                            "name": "BreakoutBuy",
                            "type": "DYNAMIC",
                            "action": "BUY",
                            "expression": "close > sma(50) and range_pct > 0.03",
                        },
                    ],
                    "consensus": {"buy": 1.3, "sell": 0.5},
                },
                {
                    "name": "Solana (Binance)",
                    "base_ticker_symbol": "SOL",
                    "quote_ticker_symbol": "USD",
                    "exchange": "CCXT_BINANCE",
                    "min_quantity": 0.05,
                    "quote_decimals": 2,
                    "quantity_decimals": 3,
                    "candles_timeframe": "HOUR1",
                    "schedule": 2,
                    "guard_config": {
                        "max_drawdown_period": 8,
                        "max_drawdown_percentage": 0.60,
                        "cooldown_timeout": 5,
                    },
                    "strategies": [
                        {
                            "name": "RsiOversoldBuy",
                            "type": "DYNAMIC",
                            "action": "BUY",
                        },
                        {
                            "name": "RsiOverboughtSell",
                            "type": "DYNAMIC",
                            "action": "SELL",
                        },
                        {
                            "name": "TrendFollowingBuy",
                            "type": "DYNAMIC",
                            "action": "BUY",
                        },
                    ],
                    "consensus": {"buy": sol_buy_consensus, "sell": 0.5},
                },
            ],
            "dynamic_quantity": cls.DYNAMIC_QUANTITY_FORMULA,
        }
        return TradingConfig.model_validate(raw_config)

    def _commit_metadata(self, role: str) -> dict[str, str]:
        metadata = {"seed_version": self.SEED_VERSION, "role": role}
        if self._tenant_id != TenantContext.DEFAULT_TENANT_ID:
            metadata["tenant_id"] = self._tenant_id
        return metadata

    def _is_current_demo_head(
        self,
        head_commit: Commit,
        validated_cfg: TradingConfig,
        head_cfg: TradingConfig,
        force: bool,
    ) -> bool:
        if head_commit.metadata.get("seed_version") != self.SEED_VERSION:
            return False
        if head_commit.metadata.get("role") != "head":
            return False
        if head_commit.parent_hash is None:
            return False
        if (
            self._tenant_id != TenantContext.DEFAULT_TENANT_ID
            and head_commit.metadata.get("tenant_id") != self._tenant_id
        ):
            return False
        if not force:
            return True
        return (
            self._vcs.checkout(head_commit.hash)
            == Serializer.to_canonical_dict(head_cfg)
            and self._vcs.checkout(head_commit.parent_hash)
            == Serializer.to_canonical_dict(validated_cfg)
        )

    def _ensure_demo_commits(self, force: bool = False) -> tuple[str, str]:
        validated_cfg = self._build_demo_trading_config(sol_buy_consensus=1.0)
        head_cfg = self._build_demo_trading_config(sol_buy_consensus=1.1)

        existing_head: Optional[Commit] = None
        try:
            existing_head = self._vcs.head("HEAD")
        except VcsError:
            existing_head = None

        if existing_head is not None and self._is_current_demo_head(
            existing_head, validated_cfg, head_cfg, force=force
        ):
            assert existing_head.parent_hash is not None
            return existing_head.parent_hash, existing_head.hash

        # Keep fixed timestamps only for a fresh repo so re-seeding on top of
        # an existing HEAD never produces backdated commits.
        validated_ts = self.VALIDATED_COMMIT_DT if existing_head is None else None
        head_ts = self.HEAD_COMMIT_DT if existing_head is None else None

        validated = self._vcs.commit(
            validated_cfg,
            author="demo-seeder",
            message="Seed deterministic demo trading configuration (validated)",
            ref="HEAD",
            metadata=self._commit_metadata("validated"),
            timestamp=validated_ts,
        )
        head = self._vcs.commit(
            head_cfg,
            author="demo-seeder",
            message="Seed deterministic demo trading configuration (head)",
            ref="HEAD",
            metadata=self._commit_metadata("head"),
            timestamp=head_ts,
        )
        return validated.hash, head.hash

    def _sync_exchange_credentials(self) -> list[str]:
        configured: list[str] = []
        for provider in self.DEMO_EXCHANGES:
            bundle = self._secret_resolver.resolve_exchange_credentials(provider)
            if not bundle.has_any:
                self.app_logger.debug(
                    "No demo credentials found for exchange %s; skipping.", provider
                )
                continue
            secret_key = bundle.secret_key
            if secret_key and provider == "REVOLUT_X":
                secret_key = ExchangeCredentialManager.validate_ed25519_private_key(
                    secret_key
                )
            encrypted_api = self._cipher.encrypt(bundle.api_key)
            encrypted_secret = self._cipher.encrypt(secret_key)
            extra = dict(bundle.extra_config) if bundle.extra_config else None
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresExchangeCredentialRepository)
                repo.save_credential(
                    provider=provider,
                    api_key=encrypted_api,
                    secret_key=encrypted_secret,
                    extra_config=extra,
                )
            configured.append(provider)
            self.app_logger.info(
                "Synced demo exchange credentials for %s from %s.",
                provider,
                bundle.source,
            )
        return configured

    def _sync_gemini_model_and_budget(
        self,
        force: bool = False,
    ) -> tuple[Optional[str], str]:
        model_cfg = self._llm_config.get_model(self._gemini_model_id)
        if model_cfg.provider != LlmProvider.GEMINI:
            raise ValueError(
                f"Configured demo LLM model '{self._gemini_model_id}' is not a Gemini model."
            )
        api_key, source = self._secret_resolver.resolve_gemini_api_key()
        with self._db_manager.get_unit_of_work() as uow:
            if api_key is not None:
                cred_repo = uow.get_repository(PostgresLlmCredentialRepository)
                cred_repo.save_credential(
                    model_id=model_cfg.model_id,
                    provider=LlmProvider.GEMINI.value,
                    api_key=api_key,
                    is_active=True,
                )
            budget_repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
            existing_budget = budget_repo.get_by_model_id(model_cfg.model_id)
            if force or existing_budget is None:
                budget_repo.save_budget(
                    LlmTokenBudget(
                        model_id=model_cfg.model_id,
                        policy_mode="enforced",
                        daily_cost_limit=self._read_decimal_env(
                            "DEMO_LLM_DAILY_COST_LIMIT",
                            self.DEFAULT_DAILY_COST_LIMIT,
                        ),
                        monthly_cost_limit=self._read_decimal_env(
                            "DEMO_LLM_MONTHLY_COST_LIMIT",
                            self.DEFAULT_MONTHLY_COST_LIMIT,
                        ),
                        warning_threshold_pct=80,
                        enforcement_mode="hard",
                        currency="USD",
                    )
                )
        if api_key is None:
            self.app_logger.warning(
                "No Gemini API key resolved for demo model '%s'; skipping activation "
                "to preserve any existing active LLM.",
                model_cfg.model_id,
            )
            return None, "none"
        self.app_logger.info(
            "Activated demo Gemini model '%s' (key source=%s).",
            model_cfg.model_id,
            source,
        )
        return model_cfg.model_id, source

    @staticmethod
    def _read_decimal_env(name: str, default: Decimal) -> Decimal:
        raw = os.getenv(name)
        if not raw or not raw.strip():
            return default
        try:
            value = Decimal(raw.strip())
            return value if value > 0 else default
        except InvalidOperation:
            return default

    def _experiment_matches_version(self, experiment_id: str) -> bool:
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresExperimentRepository)
            existing = repo.get_experiment(experiment_id)
            if existing is None:
                return False
            spec = existing.get("spec")
            if isinstance(spec, dict) and spec.get("seed_version") == self.SEED_VERSION:
                return True
            return False

    def _seed_asset(
        self,
        spec: _AssetSeedSpec,
        base_commit: str,
        rng: np.random.Generator,
    ) -> None:
        market_bars, bar_returns = self._build_market_series(spec, rng)
        start_dt = datetime.fromtimestamp(self.BASE_TIMESTAMP, tz=timezone.utc)
        end_dt = start_dt + timedelta(hours=self.BAR_COUNT - 1)
        bindings: list[dict[str, object]] = []
        report_candidates: dict[str, object] = {}

        with self._db_manager.get_unit_of_work() as uow:
            bt_repo = uow.get_repository(PostgresBacktestRepository)
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            wf_repo = uow.get_repository(PostgresWalkForwardRepository)
            trade_repo = uow.get_repository(PostgresTradeRepository)

            for idx, cid in enumerate(spec.candidate_ids):
                session_id = self._scoped_id(
                    f"demo_bt_{spec.ticker_symbol.lower()}_{cid}"
                )
                result, metrics = self._build_candidate_result(
                    spec, cid, session_id, idx, market_bars, bar_returns, rng
                )
                bt_repo.save_session(
                    self._build_backtest_session(
                        spec, session_id, base_commit, start_dt, end_dt, result.execution
                    )
                )
                bt_repo.save_result(result, metrics=metrics)
                bindings.append(
                    {
                        "candidate_id": cid,
                        "backtest_session_id": session_id,
                        "backtest_status": "COMPLETED",
                        "status": "COMPLETED",
                    }
                )
                report_candidates[cid] = self._build_report_candidate_entry(
                    spec, cid, metrics, rng
                )

            branch_id = self._scoped_id(f"demo_branch_{spec.ticker_symbol.lower()}")
            exp_repo.save_experiment(
                experiment_id=spec.experiment_id,
                name=spec.experiment_name,
                ticker_symbol=spec.ticker_symbol,
                branch_id=branch_id,
                base_commit_hash=base_commit,
                status="COMPLETED",
                spec={
                    "name": spec.experiment_name,
                    "ticker_symbol": spec.ticker_symbol,
                    "base_commit_hash": base_commit,
                    "branch_id": branch_id,
                    "seed_version": self.SEED_VERSION,
                },
                run_bindings=bindings,
                report={"candidates": report_candidates},
            )
            wf_repo.save_run(
                run_id=spec.walk_forward_id,
                ticker_symbol=spec.ticker_symbol,
                status="COMPLETED",
                spec={
                    "ticker_symbol": spec.ticker_symbol,
                    "configuration": {"vcs_commit_hash": base_commit},
                },
                summary=self._build_walk_forward_summary(spec),
                started_at=start_dt,
                completed_at=end_dt,
            )
            for live_trade in self._build_live_trades(spec, base_commit, rng):
                trade_repo.upsert(live_trade)

    def _build_backtest_session(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        spec: _AssetSeedSpec,
        session_id: str,
        base_commit: str,
        start_dt: datetime,
        end_dt: datetime,
        execution: ExecutionConfiguration,
    ) -> BacktestSession:
        return BacktestSession(
            id=session_id,
            ticker_symbol=spec.ticker_symbol,
            request=BacktestRequest(
                ticker_symbol=spec.ticker_symbol,
                start_time=start_dt,
                end_time=end_dt,
                data_source=BacktestDataSourceRequest(
                    source_type=BacktestDataSourceType.MARKET_DATA,
                ),
                initial_balance=self.INITIAL_BALANCE,
                execution=execution,
            ),
            commit_hash=base_commit,
            status=ExecutionStatus.COMPLETED,
            started_at=start_dt,
            completed_at=end_dt,
        )

    @staticmethod
    def _build_report_candidate_entry(
        spec: _AssetSeedSpec,
        cid: str,
        metrics: dict[str, object],
        rng: np.random.Generator,
    ) -> dict[str, object]:
        if cid == spec.winner_id:
            wf_oos_ret = 14.2 if not spec.use_diverged_commit else 3.5
        else:
            wf_oos_ret = round(float(rng.normal(1.2, 2.8)), 2)
        return {
            "candidate_id": cid,
            "name": cid.replace("_", " ").title(),
            "backtest": metrics,
            "walk_forward": {"aggregate_oos_return_pct": wf_oos_ret},
        }

    def _build_market_series(
        self,
        spec: _AssetSeedSpec,
        rng: np.random.Generator,
    ) -> tuple[list[MarketData], list[float]]:
        bars: list[MarketData] = []
        returns: list[float] = []
        price = spec.base_price
        for i in range(self.BAR_COUNT):
            ts = float(self.BASE_TIMESTAMP + i * self.HOUR_SECONDS)
            wave = spec.bar_step_amp * math.sin(i * 0.42)
            noise = float(rng.normal(0.0, spec.bar_step_amp * 0.25))
            bar_ret = wave + noise
            bar_volume = (spec.bar_notional_volume / max(price, 1e-6)) * float(
                rng.uniform(0.85, 1.15)
            )
            bars.append(
                MarketData(
                    volume=Decimal(f"{bar_volume:.6f}"),
                    high_price=Decimal(f"{price * 1.004:.4f}"),
                    low_price=Decimal(f"{price * 0.996:.4f}"),
                    close_price=Decimal(f"{price:.4f}"),
                    timestamp=ts,
                )
            )
            returns.append(bar_ret)
            price = max(1.0, price * (1.0 + bar_ret))
        return bars, returns

    def _build_candidate_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        spec: _AssetSeedSpec,
        candidate_id: str,
        session_id: str,
        idx: int,
        market_bars: list[MarketData],
        bar_returns: list[float],
        rng: np.random.Generator,
    ) -> tuple[BacktestResult, dict[str, object]]:
        is_winner = candidate_id == spec.winner_id
        equity = float(self.INITIAL_BALANCE)
        snapshots: list[PortfolioSnapshot] = []
        for i, market_bar in enumerate(market_bars):
            mkt_ret = bar_returns[i]
            if is_winner and not spec.use_diverged_commit:
                exposure = 0.85 if mkt_ret > 0.0 else 0.0
            elif spec.use_diverged_commit:
                phase = (i + idx * 2) % 3
                exposure = 0.7 if (phase != 0 and float(rng.random()) > 0.3) else 0.0
            else:
                exposure = 0.7 if (i + idx) % 4 < 2 else 0.1
            price = float(market_bar.close_price)
            qty = (equity * exposure) / price
            snapshots.append(
                PortfolioSnapshot(
                    timestamp=int(market_bar.timestamp),
                    cash=Decimal(f"{equity * (1.0 - exposure):.4f}"),
                    positions=(
                        {spec.ticker_symbol: Decimal(f"{qty:.6f}")}
                        if qty > 0.0
                        else {}
                    ),
                    equity=Decimal(f"{equity:.4f}"),
                )
            )
            fee_drag = spec.fee_rate * 0.25 if exposure > 0.0 else 0.0
            equity = max(100.0, equity * (1.0 + exposure * mkt_ret - fee_drag))

        trades = self._build_simulated_trades(spec, candidate_id, is_winner, rng)
        exec_cfg = ExecutionConfiguration(
            latency_ms=250.0,
            slippage_ticks=2,
            fee_rate=Decimal(str(spec.fee_rate)),
        )
        result = BacktestResult(
            session_id=session_id,
            ticker_symbol=spec.ticker_symbol,
            initial_balance=self.INITIAL_BALANCE,
            final_balance=Decimal(f"{equity:.4f}"),
            final_equity=Decimal(f"{equity:.4f}"),
            execution=exec_cfg,
            portfolio_snapshots=snapshots,
            market_series=market_bars,
            trades=trades,
        )
        pct_return = round(
            ((equity - float(self.INITIAL_BALANCE)) / float(self.INITIAL_BALANCE))
            * 100.0,
            2,
        )
        metrics: dict[str, object] = {
            "percentage_return": pct_return,
            "total_trades": len(trades),
            "absolute_pnl": round(equity - float(self.INITIAL_BALANCE), 2),
        }
        return result, metrics

    def _build_simulated_trades(
        self,
        spec: _AssetSeedSpec,
        candidate_id: str,
        is_winner: bool,
        rng: np.random.Generator,
    ) -> list[Trade]:
        trades: list[Trade] = []
        qty_val = 0.05 if spec.ticker_symbol == "BTC_USD" else 20.0
        for i in range(24):
            if not spec.use_diverged_commit:
                edge = (
                    0.018
                    if (is_winner and i % 4 != 0)
                    else (-0.006 if i % 4 == 0 else 0.007)
                )
            else:
                edge = 0.0105 if i % 3 != 0 else -0.003
            entry_p = spec.base_price * float(rng.uniform(0.98, 1.02))
            exit_p = entry_p * (1.0 + edge)
            regime = spec.regimes[i % len(spec.regimes)]
            ts = float(self.BASE_TIMESTAMP + i * 8 * self.HOUR_SECONDS)
            trades.append(
                Trade.create(
                    trade_id=self._scoped_id(
                        f"demo_sim_{spec.ticker_symbol.lower()}_{candidate_id}_{i}"
                    ),
                    ticker_symbol=spec.ticker_symbol,
                    entry_order_uuid=self._scoped_id(f"demo_se_{candidate_id}_{i}"),
                    exit_order_uuid=self._scoped_id(f"demo_sx_{candidate_id}_{i}"),
                    entry_price=Decimal(f"{entry_p:.4f}"),
                    exit_price=Decimal(f"{exit_p:.4f}"),
                    quantity=Decimal(f"{qty_val:.6f}"),
                    entry_fee=Decimal(f"{entry_p * qty_val * spec.fee_rate:.4f}"),
                    exit_fee=Decimal(f"{exit_p * qty_val * spec.fee_rate:.4f}"),
                    entry_timestamp=ts,
                    exit_timestamp=ts + 3600.0 * (1.0 + (i % 3)),
                    slippage=Decimal(f"{spec.slippage_base:.4f}"),
                    winning_strategy="DemoRegimeMomentum",
                    entry_regime=regime,
                    exit_regime=regime,
                )
            )
        return trades

    def _build_live_trades(
        self,
        spec: _AssetSeedSpec,
        base_commit: str,
        rng: np.random.Generator,
    ) -> list[Trade]:
        trades: list[Trade] = []
        start_ts = float(self.BASE_TIMESTAMP + (self.BAR_COUNT - 48) * self.HOUR_SECONDS)
        for i in range(20):
            qty = 0.05 if spec.ticker_symbol == "BTC_USD" else 10.0 + i * 2.5
            edge = 0.011 if (not spec.use_diverged_commit and i % 3 != 0) else -0.004
            entry_p = spec.base_price * float(rng.uniform(0.99, 1.01))
            exit_p = entry_p * (1.0 + edge)
            slip = (
                spec.slippage_base + i * 2.2
                if spec.correlate_live_slippage
                else spec.slippage_base * 1.2
            )
            regime = spec.live_regimes[i % len(spec.live_regimes)]
            ts = start_ts + i * 2 * self.HOUR_SECONDS
            trades.append(
                Trade.create(
                    trade_id=self._scoped_id(
                        f"demo_live_{spec.ticker_symbol.lower()}_{i}"
                    ),
                    ticker_symbol=spec.ticker_symbol,
                    entry_order_uuid=self._scoped_id(
                        f"demo_le_{spec.ticker_symbol.lower()}_{i}"
                    ),
                    exit_order_uuid=self._scoped_id(
                        f"demo_lx_{spec.ticker_symbol.lower()}_{i}"
                    ),
                    entry_price=Decimal(f"{entry_p:.4f}"),
                    exit_price=Decimal(f"{exit_p:.4f}"),
                    quantity=Decimal(f"{qty:.6f}"),
                    entry_fee=Decimal(f"{entry_p * qty * spec.fee_rate * 1.15:.4f}"),
                    exit_fee=Decimal(f"{exit_p * qty * spec.fee_rate * 1.15:.4f}"),
                    entry_timestamp=ts,
                    exit_timestamp=ts + 2700.0 + (i % 4) * 900.0,
                    slippage=Decimal(f"{slip:.4f}"),
                    commit_hash=base_commit,
                    winning_strategy="DemoRegimeMomentum",
                    entry_regime=regime,
                    exit_regime=regime,
                )
            )
        return trades

    @staticmethod
    def _build_walk_forward_summary(spec: _AssetSeedSpec) -> dict[str, object]:
        if not spec.use_diverged_commit:
            return {
                "in_sample_return_pct": 16.4,
                "out_of_sample_return_pct": 14.2,
                "aggregate_oos_return_pct": 14.2,
                "max_out_of_sample_drawdown_pct": 4.8,
                "out_of_sample_sharpe_ratio": 1.85,
                "walk_forward_efficiency_ratio": 0.87,
                "stability_classification": "ROBUST",
                "regime_breakdown": {
                    "TRENDING_UP": {
                        "return_pct": 9.1,
                        "trade_count": 10,
                        "net_pnl": 910.0,
                    },
                    "RANGING": {
                        "return_pct": 3.4,
                        "trade_count": 8,
                        "net_pnl": 340.0,
                    },
                    "HIGH_VOLATILITY": {
                        "return_pct": 1.7,
                        "trade_count": 6,
                        "net_pnl": 170.0,
                    },
                },
            }
        return {
            "in_sample_return_pct": 21.0,
            "out_of_sample_return_pct": 3.5,
            "aggregate_oos_return_pct": 3.5,
            "max_out_of_sample_drawdown_pct": 14.2,
            "out_of_sample_sharpe_ratio": 0.34,
            "walk_forward_efficiency_ratio": 0.17,
            "stability_classification": "FRAGILE",
            "regime_breakdown": {
                "TRENDING_UP": {
                    "return_pct": 3.5,
                    "trade_count": 18,
                    "net_pnl": 350.0,
                },
            },
        }
