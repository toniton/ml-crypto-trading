import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from src.database.dao.exchange_credential_dao import ExchangeCredentialDao
from src.database.repositories.providers.postgres_exchange_credential_repository import (
    PostgresExchangeCredentialRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.tenant_context import TenantContext


class TestExchangeCredentialRepository:
    @staticmethod
    def _create_session():
        engine = sa.create_engine("sqlite:///:memory:")
        SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(
            engine, tables=[ExchangeCredentialDao.__table__]
        )
        return sessionmaker(bind=engine)()

    def test_save_and_partial_update_preserves_existing_secrets(self) -> None:
        session = self._create_session()
        repo = PostgresExchangeCredentialRepository(database_session=session)

        created = repo.save_credential(
            provider="ccxt_revolutx",
            api_key="revx-key-1",
            private_key="pem-1",
            extra_config={"region": "EEA"},
        )
        session.commit()

        assert created.provider == "CCXT_REVOLUTX"
        assert created.api_key == "revx-key-1"
        assert created.private_key == "pem-1"
        assert created.extra_config == {"region": "EEA"}

        updated = repo.save_credential(
            provider="CCXT_REVOLUTX",
            extra_config={"region": "UK", "taker_fee_pct": "0.05"},
        )
        session.commit()

        assert updated.api_key == "revx-key-1"
        assert updated.private_key == "pem-1"
        assert updated.extra_config == {"region": "UK", "taker_fee_pct": "0.05"}

    def test_multi_tenant_isolation_and_delete(self) -> None:
        session = self._create_session()
        repo = PostgresExchangeCredentialRepository(database_session=session)

        with TenantContext.scope("tenant-a"):
            repo.save_credential(provider="CCXT_REVOLUTX", api_key="key-a", private_key="pem-a")
            session.commit()

        with TenantContext.scope("tenant-b"):
            assert repo.get_by_provider("CCXT_REVOLUTX") is None
            repo.save_credential(provider="CCXT_REVOLUTX", api_key="key-b", private_key="pem-b")
            session.commit()
            assert repo.get_by_provider("CCXT_REVOLUTX").api_key == "key-b"

        with TenantContext.scope("tenant-a"):
            assert repo.get_by_provider("CCXT_REVOLUTX").api_key == "key-a"
            assert repo.delete_by_provider("CCXT_REVOLUTX") is True
            session.commit()
            assert repo.get_by_provider("CCXT_REVOLUTX") is None

        with TenantContext.scope("tenant-b"):
            assert repo.get_by_provider("CCXT_REVOLUTX").api_key == "key-b"
