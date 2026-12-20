from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
from typing import Any, Optional
import uuid

from sqlalchemy import text

from src.configuration.llm_config import LlmConfig, LlmModelConfig, LlmProvider
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_llm_token_budget_repository import (
    PostgresLlmTokenBudgetRepository,
)
from src.database.repositories.providers.postgres_llm_token_usage_repository import (
    PostgresLlmTokenUsageRepository,
)
from src.database.tenant_context import TenantContext
from src.entities.llm_token_budget import (
    BudgetHealthStatus,
    EffectiveBudgetPolicy,
    ExtractedTokenUsage,
    GLOBAL_BUDGET_MODEL_ID,
    LlmBudgetStatus,
    LlmCallAttribution,
    LlmTokenBudget,
    LlmTokenUsageRecord,
    ReservationHandle,
    WindowUsageTotals,
)
from src.llm.llm_pricing_service import LlmPricingService
from src.llm.llm_usage_recorder import LlmUsageRecorder
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.metrics.collectors.llm_metrics_collector import LlmMetricsCollector

_BACKGROUND_CALLERS = frozenset({"oracle", "runtime_debug"})
_DEFAULT_OUTPUT_ESTIMATE = 1024
_DEFAULT_RESERVATION_TTL_SECONDS = 180


@dataclass(frozen=True)
class _ReservationRequest:
    """Internal bundled context passed across pre-flight reservation steps."""

    model_id: str
    provider: str
    estimated_input_tokens: int
    attribution: LlmCallAttribution
    policy: EffectiveBudgetPolicy
    est_usage: ExtractedTokenUsage
    est_cost: Optional[Decimal]
    pricing_version: str
    now: datetime


class TokenBudgetExceededError(RuntimeError):
    """Raised when an LLM request would breach an enforced token or monetary budget."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            message: str,
            model_id: str,
            window: str,
            limit_type: str,
            used_tokens: int = 0,
            limit_tokens: Optional[int] = None,
            used_cost: Optional[Decimal] = None,
            limit_cost: Optional[Decimal] = None,
            reset_at: str = "",
            currency: str = "USD",
    ):
        super().__init__(message)
        self.message = message
        self.model_id = model_id
        self.window = window
        self.limit_type = limit_type
        self.used_tokens = used_tokens
        self.limit_tokens = limit_tokens
        self.used_cost = used_cost
        self.limit_cost = limit_cost
        self.reset_at = reset_at
        self.currency = currency

    def to_dict(self) -> dict[str, Any]:
        """Serialize structured budget exceedance metadata for HTTP/SSE responses."""
        return {
            "code": "TOKEN_BUDGET_EXCEEDED",
            "message": self.message,
            "model_id": self.model_id,
            "window": self.window,
            "limit_type": self.limit_type,
            "used_tokens": self.used_tokens,
            "limit_tokens": self.limit_tokens,
            "used_cost": float(self.used_cost) if self.used_cost is not None else None,
            "limit_cost": float(self.limit_cost) if self.limit_cost is not None else None,
            "reset_at": self.reset_at,
            "currency": self.currency,
        }


class LlmTokenBudgetManager(ApplicationLoggingMixin):
    """Manages LLM token/monetary policies, atomic reservations, and live status."""

    _TENANT_LOCKS_GUARD = threading.Lock()
    _TENANT_LOCKS: dict[str, threading.RLock] = {}

    @classmethod
    def _get_tenant_lock(cls, tenant_id: str) -> threading.RLock:
        with cls._TENANT_LOCKS_GUARD:
            lock = cls._TENANT_LOCKS.get(tenant_id)
            if lock is None:
                lock = threading.RLock()
                cls._TENANT_LOCKS[tenant_id] = lock
            return lock

    @staticmethod
    def _acquire_pg_advisory_lock(uow: Any, lock_key: str) -> None:
        try:
            session = uow.session
            bind = session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": lock_key},
                )
        except AttributeError:
            return

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            llm_config: LlmConfig,
            db_manager: DatabaseManager,
            pricing_service: LlmPricingService,
            usage_recorder: LlmUsageRecorder,
            metrics_collector: Optional[LlmMetricsCollector] = None,
    ):
        self._llm_config = llm_config
        self._db_manager = db_manager
        self._pricing_service = pricing_service
        self._usage_recorder = usage_recorder
        self._metrics_collector = metrics_collector

    @staticmethod
    def _utc_day_bounds(now: datetime) -> tuple[datetime, datetime]:
        start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        return start, start + timedelta(days=1)

    @staticmethod
    def _utc_month_bounds(now: datetime) -> tuple[datetime, datetime]:
        start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
        if now.month == 12:
            end = datetime(now.year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            end = datetime(now.year, now.month + 1, 1, tzinfo=timezone.utc)
        return start, end

    def _find_model_config(self, model_id: str) -> Optional[LlmModelConfig]:
        for model in self._llm_config.models:
            if model_id in (model.id, model.name, model.model_name):
                return model
        return None

    @staticmethod
    def _policy_from_row(
            model_id: str,
            row: LlmTokenBudget,
            source: str,
            scope: str,
    ) -> EffectiveBudgetPolicy:
        return EffectiveBudgetPolicy(
            model_id=model_id,
            source=source,  # type: ignore[arg-type]
            scope=scope,  # type: ignore[arg-type]
            policy_mode=row.policy_mode,
            daily_cost_limit=row.daily_cost_limit,
            monthly_cost_limit=row.monthly_cost_limit,
            daily_token_limit=row.daily_token_limit,
            monthly_token_limit=row.monthly_token_limit,
            max_input_tokens_per_request=row.max_input_tokens_per_request,
            max_output_tokens_per_request=row.max_output_tokens_per_request,
            warning_threshold_pct=row.warning_threshold_pct,
            background_reserve_pct=row.background_reserve_pct,
            enforcement_mode=row.enforcement_mode,
            currency=row.currency,
        )

    def _resolve_yaml_fallback_policy(self, model_id: str) -> EffectiveBudgetPolicy:
        model_cfg = self._find_model_config(model_id)
        if (
            model_cfg is not None
            and model_cfg.default_budget is not None
            and model_cfg.default_budget.policy_mode != "inherit"
        ):
            db_default = model_cfg.default_budget
            return EffectiveBudgetPolicy(
                model_id=model_id,
                source="yaml",
                scope="model",
                policy_mode=db_default.policy_mode,
                daily_cost_limit=db_default.daily_cost_limit,
                monthly_cost_limit=db_default.monthly_cost_limit,
                daily_token_limit=db_default.daily_token_limit,
                monthly_token_limit=db_default.monthly_token_limit,
                max_input_tokens_per_request=db_default.max_input_tokens_per_request,
                max_output_tokens_per_request=db_default.max_output_tokens_per_request,
                warning_threshold_pct=db_default.warning_threshold_pct,
                background_reserve_pct=db_default.background_reserve_pct,
                enforcement_mode=db_default.enforcement_mode,
            )

        if (
            self._llm_config.default_budget is not None
            and self._llm_config.default_budget.policy_mode != "inherit"
        ):
            yaml_global = self._llm_config.default_budget
            return EffectiveBudgetPolicy(
                model_id=model_id,
                source="yaml",
                scope="global",
                policy_mode=yaml_global.policy_mode,
                daily_cost_limit=yaml_global.daily_cost_limit,
                monthly_cost_limit=yaml_global.monthly_cost_limit,
                daily_token_limit=yaml_global.daily_token_limit,
                monthly_token_limit=yaml_global.monthly_token_limit,
                max_input_tokens_per_request=yaml_global.max_input_tokens_per_request,
                max_output_tokens_per_request=yaml_global.max_output_tokens_per_request,
                warning_threshold_pct=yaml_global.warning_threshold_pct,
                background_reserve_pct=yaml_global.background_reserve_pct,
                enforcement_mode=yaml_global.enforcement_mode,
            )

        return EffectiveBudgetPolicy(
            model_id=model_id,
            source="default",
            scope="global",
            policy_mode="unlimited",
        )

    def _resolve_policy_with_rows(
            self,
            model_id: str,
            model_row: Optional[LlmTokenBudget],
            global_row: Optional[LlmTokenBudget],
    ) -> EffectiveBudgetPolicy:
        if model_row is not None and model_row.policy_mode != "inherit":
            return self._policy_from_row(model_id, model_row, "model", "model")

        model_cfg = self._find_model_config(model_id)
        if (
            model_row is None
            and model_cfg is not None
            and model_cfg.default_budget is not None
            and model_cfg.default_budget.policy_mode != "inherit"
        ):
            db_default = model_cfg.default_budget
            return EffectiveBudgetPolicy(
                model_id=model_id,
                source="yaml",
                scope="model",
                policy_mode=db_default.policy_mode,
                daily_cost_limit=db_default.daily_cost_limit,
                monthly_cost_limit=db_default.monthly_cost_limit,
                daily_token_limit=db_default.daily_token_limit,
                monthly_token_limit=db_default.monthly_token_limit,
                max_input_tokens_per_request=db_default.max_input_tokens_per_request,
                max_output_tokens_per_request=db_default.max_output_tokens_per_request,
                warning_threshold_pct=db_default.warning_threshold_pct,
                background_reserve_pct=db_default.background_reserve_pct,
                enforcement_mode=db_default.enforcement_mode,
            )

        if global_row is not None and global_row.policy_mode != "inherit":
            return self._policy_from_row(model_id, global_row, "global", "global")

        if (
            self._llm_config.default_budget is not None
            and self._llm_config.default_budget.policy_mode != "inherit"
        ):
            yaml_global = self._llm_config.default_budget
            return EffectiveBudgetPolicy(
                model_id=model_id,
                source="yaml",
                scope="global",
                policy_mode=yaml_global.policy_mode,
                daily_cost_limit=yaml_global.daily_cost_limit,
                monthly_cost_limit=yaml_global.monthly_cost_limit,
                daily_token_limit=yaml_global.daily_token_limit,
                monthly_token_limit=yaml_global.monthly_token_limit,
                max_input_tokens_per_request=yaml_global.max_input_tokens_per_request,
                max_output_tokens_per_request=yaml_global.max_output_tokens_per_request,
                warning_threshold_pct=yaml_global.warning_threshold_pct,
                background_reserve_pct=yaml_global.background_reserve_pct,
                enforcement_mode=yaml_global.enforcement_mode,
            )

        return EffectiveBudgetPolicy(
            model_id=model_id,
            source="default",
            scope="global",
            policy_mode="unlimited",
        )

    def resolve_policy(self, model_id: str) -> EffectiveBudgetPolicy:
        """Resolve effective policy hierarchy: model -> __global__ -> YAML -> unlimited."""
        model_row: Optional[LlmTokenBudget] = None
        global_row: Optional[LlmTokenBudget] = None
        try:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
                fetched_model = repo.get_by_model_id(model_id)
                if isinstance(fetched_model, LlmTokenBudget):
                    model_row = fetched_model
                if model_id != GLOBAL_BUDGET_MODEL_ID:
                    fetched_global = repo.get_by_model_id(GLOBAL_BUDGET_MODEL_ID)
                    if isinstance(fetched_global, LlmTokenBudget):
                        global_row = fetched_global
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("Could not resolve budget policy for '%s': %s", model_id, exc)
        return self._resolve_policy_with_rows(model_id, model_row, global_row)

    def _find_compatible_local_fallback(
            self,
            attribution: LlmCallAttribution,
    ) -> Optional[str]:
        if attribution.critical:
            return None
        required = set(attribution.required_capabilities)
        for candidate in self._llm_config.models:
            if candidate.provider != LlmProvider.OLLAMA:
                continue
            if required.issubset(set(candidate.capabilities)):
                return candidate.model_id
        return None

    @staticmethod
    def _reserve_ratio(policy: EffectiveBudgetPolicy, attribution: LlmCallAttribution) -> Decimal:
        is_background = attribution.caller_source in _BACKGROUND_CALLERS
        if is_background and policy.background_reserve_pct > 0:
            return Decimal(max(0, 100 - policy.background_reserve_pct)) / Decimal("100")
        return Decimal("1")

    @staticmethod
    def _check_single_window(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            model_id: str,
            window: str,
            used: WindowUsageTotals,
            cost_limit: Optional[Decimal],
            token_limit: Optional[int],
            est_cost: Optional[Decimal],
            est_tokens: int,
            reserve_ratio: Decimal,
            reset_iso: str,
            currency: str,
    ) -> Optional[TokenBudgetExceededError]:
        if cost_limit is not None:
            if est_cost is None:
                return TokenBudgetExceededError(
                    message=(
                        f"Model '{model_id}' has no pricing configured and cannot be checked "
                        f"against the {window} AI spend limit (${float(cost_limit):.2f}). "
                        "Configure model pricing or use token limits."
                    ),
                    model_id=model_id,
                    window=window,
                    limit_type="cost",
                    used_tokens=used.total_tokens,
                    limit_tokens=token_limit,
                    used_cost=used.estimated_cost,
                    limit_cost=cost_limit,
                    reset_at=reset_iso,
                    currency=currency,
                )
            if used.estimated_cost + est_cost > cost_limit * reserve_ratio:
                return TokenBudgetExceededError(
                    message=(
                        f"{window.title()} AI spend limit (${float(cost_limit):.2f}) "
                        f"reached for {model_id}. Resets at {reset_iso}."
                    ),
                    model_id=model_id,
                    window=window,
                    limit_type="cost",
                    used_tokens=used.total_tokens,
                    limit_tokens=token_limit,
                    used_cost=used.estimated_cost,
                    limit_cost=cost_limit,
                    reset_at=reset_iso,
                    currency=currency,
                )
        if token_limit is not None and used.total_tokens + est_tokens > int(
            Decimal(token_limit) * reserve_ratio
        ):
            return TokenBudgetExceededError(
                message=(
                    f"{window.title()} AI token limit ({token_limit:,}) "
                    f"reached for {model_id}. Resets at {reset_iso}."
                ),
                model_id=model_id,
                window=window,
                limit_type="tokens",
                used_tokens=used.total_tokens,
                limit_tokens=token_limit,
                used_cost=used.estimated_cost,
                limit_cost=cost_limit,
                reset_at=reset_iso,
                currency=currency,
            )
        return None

    def _check_window_breach(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            model_id: str,
            policy: EffectiveBudgetPolicy,
            attribution: LlmCallAttribution,
            daily_used: WindowUsageTotals,
            monthly_used: WindowUsageTotals,
            est_input_tokens: int,
            est_total_tokens: int,
            est_cost: Optional[Decimal],
            daily_reset: datetime,
            monthly_reset: datetime,
    ) -> Optional[TokenBudgetExceededError]:
        if (
            policy.max_input_tokens_per_request is not None
            and est_input_tokens > policy.max_input_tokens_per_request
        ):
            return TokenBudgetExceededError(
                message=(
                    f"Estimated request size ({est_input_tokens:,} tokens) exceeds the "
                    f"per-request limit ({policy.max_input_tokens_per_request:,} tokens) "
                    f"for {model_id}."
                ),
                model_id=model_id,
                window="request",
                limit_type="tokens",
                used_tokens=est_input_tokens,
                limit_tokens=policy.max_input_tokens_per_request,
                currency=policy.currency,
            )

        ratio = self._reserve_ratio(policy, attribution)
        return self._check_single_window(
            model_id, "daily", daily_used, policy.daily_cost_limit, policy.daily_token_limit,
            est_cost, est_total_tokens, ratio, daily_reset.isoformat(), policy.currency,
        ) or self._check_single_window(
            model_id, "monthly", monthly_used, policy.monthly_cost_limit, policy.monthly_token_limit,
            est_cost, est_total_tokens, ratio, monthly_reset.isoformat(), policy.currency,
        )

    def _build_estimated_usage(
            self,
            model_id: str,
            estimated_input_tokens: int,
            policy: EffectiveBudgetPolicy,
            model_row: Optional[LlmTokenBudget],
    ) -> tuple[ExtractedTokenUsage, Optional[Decimal], Optional[str]]:
        model_cfg = self._find_model_config(model_id)
        est_output = (
            policy.max_output_tokens_per_request
            or (model_cfg.max_tokens if model_cfg is not None else None)
            or _DEFAULT_OUTPUT_ESTIMATE
        )
        in_tokens = max(1, estimated_input_tokens)
        out_tokens = max(0, est_output)
        est_usage = ExtractedTokenUsage(
            input_tokens=in_tokens,
            output_tokens=out_tokens,
            total_tokens=in_tokens + out_tokens,
            is_estimated=True,
        )
        est_cost_res = self._pricing_service.estimate_cost(
            model_id=model_id,
            usage=est_usage,
            budget_override=model_row,
        )
        return est_usage, est_cost_res.estimated_cost, est_cost_res.pricing_version

    def _reserve_local_fallback(
            self,
            budget_repo: PostgresLlmTokenBudgetRepository,
            usage_repo: PostgresLlmTokenUsageRepository,
            req: _ReservationRequest,
            breach: TokenBudgetExceededError,
    ) -> ReservationHandle:
        candidate = self._find_compatible_local_fallback(req.attribution)
        if candidate is None:
            raise breach

        rows_valid, model_row, global_row = self._load_locked_rows(budget_repo, candidate)
        if not rows_valid:
            raise breach

        cand_policy = self._resolve_policy_with_rows(candidate, model_row, global_row)
        cand_usage, cand_cost, cand_pricing_version = self._build_estimated_usage(
            candidate, req.estimated_input_tokens, cand_policy, model_row
        )
        cand_req = _ReservationRequest(
            model_id=candidate,
            provider=LlmProvider.OLLAMA.value,
            estimated_input_tokens=req.estimated_input_tokens,
            attribution=req.attribution,
            policy=cand_policy,
            est_usage=cand_usage,
            est_cost=cand_cost,
            pricing_version=cand_pricing_version or "unpriced",
            now=req.now,
        )
        if cand_policy.policy_mode == "enforced":
            day_start, day_reset = self._utc_day_bounds(cand_req.now)
            month_start, month_reset = self._utc_month_bounds(cand_req.now)
            scope_model = candidate if cand_policy.scope == "model" else None
            daily_used = usage_repo.sum_window_usage(scope_model, day_start, cand_req.now)
            monthly_used = usage_repo.sum_window_usage(scope_model, month_start, cand_req.now)
            if isinstance(daily_used, WindowUsageTotals) and isinstance(
                monthly_used, WindowUsageTotals
            ):
                cand_breach = self._check_window_breach(
                    candidate,
                    cand_policy,
                    cand_req.attribution,
                    daily_used,
                    monthly_used,
                    max(1, cand_req.estimated_input_tokens),
                    cand_req.est_usage.total_tokens,
                    cand_cost,
                    day_reset,
                    month_reset,
                )
                if cand_breach is not None:
                    raise cand_breach

        warning_msg = f"Switched to local model '{candidate}' because {breach.message}"
        return self._persist_reservation(
            usage_repo,
            cand_req,
            action="fallback_local",
            warning_msg=warning_msg,
            fallback_model_id=candidate,
        )

    def _persist_reservation(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            usage_repo: PostgresLlmTokenUsageRepository,
            req: _ReservationRequest,
            action: str,
            warning_msg: Optional[str],
            fallback_model_id: Optional[str] = None,
    ) -> ReservationHandle:
        model_cfg = self._find_model_config(req.model_id)
        timeout_sec = int(model_cfg.timeout) if (model_cfg and model_cfg.timeout) else 120
        reservation_id = uuid.uuid4().hex
        request_id = req.attribution.request_id or reservation_id
        expires_at = req.now + timedelta(
            seconds=max(_DEFAULT_RESERVATION_TTL_SECONDS, timeout_sec + 60)
        )
        usage_repo.create_reservation(
            LlmTokenUsageRecord(
                reservation_id=reservation_id,
                request_id=request_id,
                model_id=req.model_id,
                provider=req.provider,
                caller_source=req.attribution.caller_source,
                agent_name=req.attribution.agent_name,
                workflow=req.attribution.workflow,
                operation=req.attribution.operation,
                status="reserved",
                input_tokens=req.est_usage.input_tokens,
                output_tokens=req.est_usage.output_tokens,
                total_tokens=req.est_usage.total_tokens,
                estimated_cost=req.est_cost,
                currency=req.policy.currency,
                pricing_version=req.pricing_version or "unpriced",
                is_estimated=True,
                expires_at=expires_at,
            )
        )
        return ReservationHandle(
            reservation_id=reservation_id,
            request_id=request_id,
            model_id=req.model_id,
            provider=req.provider,
            action=action,  # type: ignore[arg-type]
            warning_message=warning_msg,
            fallback_model_id=fallback_model_id,
            estimated_reserved_tokens=req.est_usage.total_tokens,
            estimated_reserved_cost=req.est_cost or Decimal("0"),
        )

    def _evaluate_policy_for_reservation(
            self,
            budget_repo: PostgresLlmTokenBudgetRepository,
            usage_repo: PostgresLlmTokenUsageRepository,
            req: _ReservationRequest,
    ) -> tuple[bool, str, Optional[str], Optional[ReservationHandle]]:
        if req.policy.policy_mode != "enforced":
            return True, "allow", None, None

        day_start, day_reset = self._utc_day_bounds(req.now)
        month_start, month_reset = self._utc_month_bounds(req.now)
        scope_model = req.model_id if req.policy.scope == "model" else None
        daily_used = usage_repo.sum_window_usage(scope_model, day_start, req.now)
        monthly_used = usage_repo.sum_window_usage(scope_model, month_start, req.now)
        if not isinstance(daily_used, WindowUsageTotals) or not isinstance(
            monthly_used, WindowUsageTotals
        ):
            return False, "allow", None, None

        breach = self._check_window_breach(
            req.model_id,
            req.policy,
            req.attribution,
            daily_used,
            monthly_used,
            max(1, req.estimated_input_tokens),
            req.est_usage.total_tokens,
            req.est_cost,
            day_reset,
            month_reset,
        )
        if breach is None:
            return True, "allow", None, None
        if req.policy.enforcement_mode == "soft":
            return True, "soft_warning", breach.message, None
        if req.policy.enforcement_mode == "fallback_local":
            fallback_handle = self._reserve_local_fallback(
                budget_repo, usage_repo, req, breach
            )
            return True, "fallback_local", None, fallback_handle
        raise breach

    @staticmethod
    def _load_locked_rows(
            budget_repo: PostgresLlmTokenBudgetRepository,
            model_id: str,
    ) -> tuple[bool, Optional[LlmTokenBudget], Optional[LlmTokenBudget]]:
        model_row = budget_repo.get_by_model_id(model_id, for_update=True)
        global_row = (
            budget_repo.get_by_model_id(GLOBAL_BUDGET_MODEL_ID, for_update=True)
            if model_id != GLOBAL_BUDGET_MODEL_ID
            else model_row
        )
        if (model_row is not None and not isinstance(model_row, LlmTokenBudget)) or (
            global_row is not None and not isinstance(global_row, LlmTokenBudget)
        ):
            return False, None, None
        return True, model_row, global_row

    def _reserve_in_uow(
            self,
            uow: Any,
            model_id: str,
            provider: str,
            estimated_input_tokens: int,
            attribution: LlmCallAttribution,
    ) -> Optional[ReservationHandle]:
        now = datetime.now(timezone.utc)
        budget_repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
        rows_valid, model_row, global_row = self._load_locked_rows(budget_repo, model_id)
        if not rows_valid:
            return None

        usage_repo = uow.get_repository(PostgresLlmTokenUsageRepository)
        policy = self._resolve_policy_with_rows(model_id, model_row, global_row)
        if policy.policy_mode == "enforced" and (
            (policy.scope == "model" and model_row is None)
            or (policy.scope == "global" and global_row is None)
        ):
            tenant_id = TenantContext.get_current_tenant_id()
            lock_scope = GLOBAL_BUDGET_MODEL_ID if policy.scope == "global" else model_id
            self._acquire_pg_advisory_lock(uow, f"llm_budget:{tenant_id}:{lock_scope}")

        usage_repo.expire_stale_reservations(now)
        est_usage, est_cost, pricing_version = self._build_estimated_usage(
            model_id, estimated_input_tokens, policy, model_row
        )
        return self._execute_reservation_step(
            budget_repo,
            usage_repo,
            _ReservationRequest(
                model_id=model_id,
                provider=provider,
                estimated_input_tokens=estimated_input_tokens,
                attribution=attribution,
                policy=policy,
                est_usage=est_usage,
                est_cost=est_cost,
                pricing_version=pricing_version or "unpriced",
                now=now,
            ),
        )

    def _execute_reservation_step(
            self,
            budget_repo: PostgresLlmTokenBudgetRepository,
            usage_repo: PostgresLlmTokenUsageRepository,
            req: _ReservationRequest,
    ) -> Optional[ReservationHandle]:
        valid, action, warning_msg, fallback = self._evaluate_policy_for_reservation(
            budget_repo, usage_repo, req
        )
        if not valid:
            return None
        if fallback is not None:
            return fallback
        return self._persist_reservation(usage_repo, req, action, warning_msg)

    def _emit_reservation_event_safely(
            self,
            handle: Optional[ReservationHandle],
            model_id: str,
            caller_source: str,
    ) -> None:
        if self._metrics_collector is None or handle is None:
            return
        if handle.action == "fallback_local" and handle.fallback_model_id:
            self._metrics_collector.record_fallback_local(
                from_model_id=model_id,
                to_model_id=handle.fallback_model_id,
                caller_source=caller_source,
            )
        elif handle.action == "soft_warning":
            self._metrics_collector.record_budget_exceeded(
                model_id=model_id,
                caller_source=caller_source,
                limit_type="budget",
                window="window",
                enforcement_mode="soft",
            )

    def reserve(
            self,
            model_id: str,
            provider: str,
            estimated_input_tokens: int,
            attribution: LlmCallAttribution,
    ) -> Optional[ReservationHandle]:
        """Atomically verify budgets and reserve estimated max consumption in DB."""
        handle: Optional[ReservationHandle] = None
        breach_to_raise: Optional[TokenBudgetExceededError] = None
        tenant_lock = self._get_tenant_lock(TenantContext.get_current_tenant_id())
        try:
            with tenant_lock:
                with self._db_manager.get_unit_of_work() as uow:
                    handle = self._reserve_in_uow(
                        uow, model_id, provider, estimated_input_tokens, attribution
                    )
        except TokenBudgetExceededError as exc:
            breach_to_raise = exc
        except Exception as exc:  # pylint: disable=broad-except
            yaml_policy = self._resolve_yaml_fallback_policy(model_id)
            if (
                yaml_policy.policy_mode in ("unlimited", "disabled")
                or yaml_policy.enforcement_mode == "soft"
            ):
                self.app_logger.warning(
                    "Token budget pre-flight bypassed due to storage error: %s", exc
                )
                return None
            self.app_logger.warning(
                "Token budget pre-flight failing closed due to storage error: %s", exc
            )
            breach_to_raise = TokenBudgetExceededError(
                message=(
                    f"AI budget ledger is temporarily unavailable; blocking call for "
                    f"{model_id} under hard enforcement."
                ),
                model_id=model_id,
                window="daily",
                limit_type="storage",
                currency=yaml_policy.currency,
            )

        if breach_to_raise is not None:
            if self._metrics_collector is not None:
                self._metrics_collector.record_budget_exceeded(
                    model_id=breach_to_raise.model_id,
                    caller_source=attribution.caller_source,
                    limit_type=breach_to_raise.limit_type,
                    window=breach_to_raise.window,
                    enforcement_mode="hard",
                )
            raise breach_to_raise

        self._emit_reservation_event_safely(handle, model_id, attribution.caller_source)
        return handle

    def finalize(
            self,
            handle: Optional[ReservationHandle],
            usage: ExtractedTokenUsage,
            status: str = "completed",
            duration_ms: Optional[float] = None,
    ) -> None:
        """Finalize an active reservation with actual provider usage."""
        if handle is None:
            return
        self._usage_recorder.finalize_usage(
            reservation_id=handle.reservation_id,
            model_id=handle.model_id,
            usage=usage,
            status=status,  # type: ignore[arg-type]
            duration_ms=duration_ms,
        )
        self._record_utilization_safely(handle.model_id)

    def _record_utilization_safely(self, model_id: str) -> None:
        if self._metrics_collector is None:
            return
        try:
            budget_status = self.get_budget_status(model_id)
            if budget_status.policy_mode != "enforced":
                return
            daily_ratio = (
                budget_status.daily_usage_pct / 100.0
                if budget_status.daily_usage_pct is not None
                else None
            )
            monthly_ratio = (
                budget_status.monthly_usage_pct / 100.0
                if budget_status.monthly_usage_pct is not None
                else None
            )
            daily_remaining = (
                max(0.0, float(budget_status.daily_cost_limit - budget_status.daily_cost_used))
                if budget_status.daily_cost_limit is not None
                else None
            )
            self._metrics_collector.record_budget_utilization(
                model_id=model_id,
                daily_pct=daily_ratio,
                monthly_pct=monthly_ratio,
                daily_cost_remaining=daily_remaining,
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "Could not emit budget utilization gauges for '%s': %s",
                model_id,
                exc,
            )

    def _load_policy_rows_readonly(
            self,
            model_id: str,
    ) -> tuple[Optional[LlmTokenBudget], Optional[LlmTokenBudget]]:
        model_row: Optional[LlmTokenBudget] = None
        global_row: Optional[LlmTokenBudget] = None
        try:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
                fetched_model = repo.get_by_model_id(model_id)
                if isinstance(fetched_model, LlmTokenBudget):
                    model_row = fetched_model
                if model_id != GLOBAL_BUDGET_MODEL_ID:
                    fetched_global = repo.get_by_model_id(GLOBAL_BUDGET_MODEL_ID)
                    if isinstance(fetched_global, LlmTokenBudget):
                        global_row = fetched_global
        except Exception:  # pylint: disable=broad-except
            pass
        return model_row, global_row

    def _window_status_inputs(
            self,
            model_id: str,
            now: datetime,
    ) -> tuple[EffectiveBudgetPolicy, bool, str, WindowUsageTotals, WindowUsageTotals]:
        day_start, _ = self._utc_day_bounds(now)
        month_start, _ = self._utc_month_bounds(now)
        model_row, global_row = self._load_policy_rows_readonly(model_id)
        policy = self._resolve_policy_with_rows(model_id, model_row, global_row)
        rates = self._pricing_service.get_rates(model_id, budget_override=model_row)
        scope_model = (
            model_id
            if (model_id != GLOBAL_BUDGET_MODEL_ID and policy.scope == "model")
            else None
        )
        return (
            policy,
            rates.source != "unpriced",
            rates.pricing_version,
            self._usage_recorder.get_window_totals(scope_model, day_start, now),
            self._usage_recorder.get_window_totals(scope_model, month_start, now),
        )

    def get_budget_status(self, model_id: str) -> LlmBudgetStatus:
        """Compute live daily/monthly usage & health status for a model or __global__."""
        now = datetime.now(timezone.utc)
        _, day_reset = self._utc_day_bounds(now)
        _, month_reset = self._utc_month_bounds(now)
        policy, is_priced, pricing_version, daily, monthly = self._window_status_inputs(
            model_id, now
        )
        daily_pct = self._max_pct(
            daily.total_tokens, policy.daily_token_limit, daily.estimated_cost, policy.daily_cost_limit
        )
        monthly_pct = self._max_pct(
            monthly.total_tokens, policy.monthly_token_limit, monthly.estimated_cost, policy.monthly_cost_limit
        )

        return LlmBudgetStatus(
            model_id=model_id,
            policy_mode=policy.policy_mode,
            policy_source=policy.source,
            enforcement_mode=policy.enforcement_mode,
            status=self._compute_health_status(policy, daily_pct, monthly_pct),
            currency=policy.currency,
            pricing_version=pricing_version,
            is_priced=is_priced,
            daily_tokens_used=daily.total_tokens,
            daily_token_limit=policy.daily_token_limit,
            monthly_tokens_used=monthly.total_tokens,
            monthly_token_limit=policy.monthly_token_limit,
            daily_cost_used=daily.estimated_cost,
            daily_cost_limit=policy.daily_cost_limit,
            monthly_cost_used=monthly.estimated_cost,
            monthly_cost_limit=policy.monthly_cost_limit,
            max_input_tokens_per_request=policy.max_input_tokens_per_request,
            max_output_tokens_per_request=policy.max_output_tokens_per_request,
            warning_threshold_pct=policy.warning_threshold_pct,
            background_reserve_pct=policy.background_reserve_pct,
            daily_usage_pct=daily_pct,
            monthly_usage_pct=monthly_pct,
            daily_reset_at=day_reset.isoformat(),
            monthly_reset_at=month_reset.isoformat(),
        )

    @staticmethod
    def _max_pct(
            tokens_used: int,
            token_limit: Optional[int],
            cost_used: Decimal,
            cost_limit: Optional[Decimal],
    ) -> Optional[float]:
        candidates: list[float] = []
        if token_limit is not None and token_limit > 0:
            candidates.append(round((tokens_used / token_limit) * 100.0, 2))
        if cost_limit is not None and cost_limit > Decimal("0"):
            candidates.append(round(float(cost_used / cost_limit) * 100.0, 2))
        return max(candidates) if candidates else None

    @staticmethod
    def _compute_health_status(
            policy: EffectiveBudgetPolicy,
            daily_pct: Optional[float],
            monthly_pct: Optional[float],
    ) -> BudgetHealthStatus:
        if policy.policy_mode == "disabled":
            return "disabled"
        if policy.policy_mode == "unlimited":
            return "unlimited"
        max_pct = max(
            (p for p in (daily_pct, monthly_pct) if p is not None),
            default=None,
        )
        if max_pct is None:
            return "unlimited"
        if max_pct >= 100.0:
            return "exceeded"
        if max_pct >= float(policy.warning_threshold_pct):
            return "warning"
        return "ok"

    def list_budgets_status(self) -> dict[str, Any]:
        """Return global default policy status plus statuses for all registered models."""
        global_status = self.get_budget_status(GLOBAL_BUDGET_MODEL_ID)
        per_model = [
            self.get_budget_status(model.model_id)
            for model in self._llm_config.models
        ]
        return {
            "global_budget": self._serialize_status(global_status),
            "budgets": [self._serialize_status(item) for item in per_model],
        }

    def upsert_budget(self, model_id: str, payload: LlmTokenBudget) -> dict[str, Any]:
        """Persist or update a budget policy for a registered model or __global__."""
        if model_id != GLOBAL_BUDGET_MODEL_ID:
            # Validates model exists when not global
            self._llm_config.get_model(model_id)

        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
            repo.save_budget(payload.model_copy(update={"model_id": model_id}))

        return self._serialize_status(self.get_budget_status(model_id))

    def delete_budget(self, model_id: str) -> bool:
        """Delete a stored budget policy so the model reverts to inheritance."""
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
            return repo.delete_by_model_id(model_id)

    def get_usage_report(self, days: int = 7, model_id: Optional[str] = None) -> dict[str, Any]:
        """Aggregate usage & cost breakdown for the past N UTC days."""
        clamped_days = max(1, min(90, days))
        now = datetime.now(timezone.utc)
        window_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc) - timedelta(
            days=clamped_days - 1
        )
        return self._usage_recorder.get_usage_report(
            window_start=window_start,
            model_id=model_id,
        )

    @staticmethod
    def _serialize_status(status: LlmBudgetStatus) -> dict[str, Any]:
        return status.model_dump(mode="json")
