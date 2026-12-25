from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, func

from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.tenant_context import TenantContext


class PromotionPolicyDao(SqlAlchemyDatabaseManager.BaseTableModel):
    """Persisted promotion gate policy thresholds and toggles."""

    __tablename__ = "promotion_policies"

    id = Column(String(64), primary_key=True)
    user_id = Column(
        String(64),
        primary_key=True,
        nullable=False,
        default=TenantContext.get_current_tenant_id,
    )
    require_prior_backtest = Column(Boolean, nullable=False, default=True)
    require_paper_simulation = Column(Boolean, nullable=False, default=True)
    default_simulation_duration_minutes = Column(Integer, nullable=False, default=1440)
    min_trades = Column(Integer, nullable=False, default=5)
    max_drawdown_pct = Column(Float, nullable=False, default=15.0)
    require_baseline_comparison = Column(Boolean, nullable=False, default=True)
    min_return_vs_baseline_pct = Column(Float, nullable=False, default=0.0)
    require_telemetry = Column(Boolean, nullable=False, default=True)
    max_runtime_errors = Column(Integer, nullable=False, default=0)
    require_statistical_validation = Column(Boolean, nullable=False, default=False)
    min_effective_sample_size = Column(Float, nullable=False, default=30.0)
    min_deflated_sharpe_ratio = Column(Float, nullable=False, default=0.95)
    max_pbo = Column(Float, nullable=False, default=0.50)
    max_placebo_p_value = Column(Float, nullable=False, default=0.05)
    min_break_even_cost_multiplier = Column(Float, nullable=False, default=1.5)
    updated_by = Column(String(64), nullable=False, default="system")
    created_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),  # pylint: disable=not-callable
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),  # pylint: disable=not-callable
        onupdate=func.now(),  # pylint: disable=not-callable
        nullable=False,
    )
