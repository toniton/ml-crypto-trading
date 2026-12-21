from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)

from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager


class LlmTokenBudgetDao(SqlAlchemyDatabaseManager.BaseTableModel):
    """SQLAlchemy ORM model for tenant-scoped LLM token and monetary budget policies."""

    __tablename__ = "llm_token_budgets"

    id = Column(Integer, primary_key=True, autoincrement=True)
    model_id = Column(String(128), index=True, nullable=False)
    policy_mode = Column(String(32), default="enforced", server_default="enforced", nullable=False)
    daily_cost_limit = Column(Numeric(12, 6), nullable=True)
    monthly_cost_limit = Column(Numeric(12, 6), nullable=True)
    daily_token_limit = Column(BigInteger, nullable=True)
    monthly_token_limit = Column(BigInteger, nullable=True)
    max_input_tokens_per_request = Column(Integer, nullable=True)
    max_output_tokens_per_request = Column(Integer, nullable=True)
    warning_threshold_pct = Column(Integer, default=80, server_default="80", nullable=False)
    background_reserve_pct = Column(Integer, default=20, server_default="20", nullable=False)
    enforcement_mode = Column(String(32), default="hard", server_default="hard", nullable=False)
    custom_input_cost_per_1m = Column(Numeric(12, 6), nullable=True)
    custom_output_cost_per_1m = Column(Numeric(12, 6), nullable=True)
    custom_cached_input_cost_per_1m = Column(Numeric(12, 6), nullable=True)
    currency = Column(String(8), default="USD", server_default="USD", nullable=False)
    created_timestamp = Column(
        DateTime(timezone=True),
        server_default=func.now(),  # pylint: disable=not-callable
        nullable=False,
    )
    last_updated_timestamp = Column(
        DateTime(timezone=True),
        server_default=func.now(),  # pylint: disable=not-callable
        onupdate=func.now(),  # pylint: disable=not-callable
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "model_id",
            name="uq_llm_token_budgets_user_model",
        ),
    )
