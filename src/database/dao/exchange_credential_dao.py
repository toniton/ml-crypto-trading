from __future__ import annotations

from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)

from src.database.dao.blob_dao import JSON_TYPE
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager


class ExchangeCredentialDao(SqlAlchemyDatabaseManager.BaseTableModel):
    """SQLAlchemy ORM model for tenant-scoped exchange credentials."""

    __tablename__ = "exchange_credentials"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(64), index=True, nullable=False)
    api_key = Column(Text, nullable=True)
    secret_key = Column(Text, nullable=True)
    private_key = Column(Text, nullable=True)
    extra_config = Column(JSON_TYPE, server_default="{}", nullable=False)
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
            "provider",
            name="uq_exchange_credentials_user_provider",
        ),
    )
