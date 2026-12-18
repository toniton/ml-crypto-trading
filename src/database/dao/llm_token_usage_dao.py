from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    func,
)

from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager


class LlmTokenUsageDao(SqlAlchemyDatabaseManager.BaseTableModel):
    """SQLAlchemy ORM ledger for reserved and finalized LLM token & cost consumption."""

    __tablename__ = "llm_token_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    reservation_id = Column(String(64), unique=True, index=True, nullable=False)
    request_id = Column(String(64), index=True, nullable=False)
    model_id = Column(String(128), index=True, nullable=False)
    provider = Column(String(64), nullable=False)
    caller_source = Column(String(32), default="other", server_default="other", nullable=False)
    agent_name = Column(String(64), default="", server_default="", nullable=False)
    workflow = Column(String(64), default="", server_default="", nullable=False)
    operation = Column(String(32), default="generate", server_default="generate", nullable=False)
    status = Column(String(16), default="reserved", server_default="reserved", nullable=False)
    input_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    output_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    cached_input_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    reasoning_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    total_tokens = Column(Integer, default=0, server_default="0", nullable=False)
    estimated_cost = Column(Numeric(14, 8), nullable=True)
    currency = Column(String(8), default="USD", server_default="USD", nullable=False)
    pricing_version = Column(
        String(32), default="unpriced", server_default="unpriced", nullable=False
    )
    is_estimated = Column(Boolean, default=False, server_default="false", nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=True)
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
        Index(
            "ix_llm_token_usage_user_model_created",
            "user_id",
            "model_id",
            "created_timestamp",
        ),
        Index(
            "ix_llm_token_usage_user_status_expires",
            "user_id",
            "status",
            "expires_at",
        ),
    )
