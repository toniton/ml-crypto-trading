from decimal import Decimal
from unittest.mock import MagicMock, Mock

import pytest

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
    ExecutionConfiguration,
)
from src.agent.backtest.backtest_service import BacktestService
from src.database import NoopDatabaseManager
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityError


def _make_service(runner=None):
    source = BacktestDataSourceRequest(
        source_type=BacktestDataSourceType.CSV, path="/data"
    )
    return BacktestService(
        runner=runner or Mock(),
        data_source_request=source,
        initial_balance=Decimal("10000.0"),
        execution=ExecutionConfiguration(),
        db_manager=NoopDatabaseManager(),
    )


class TestBacktestService:
    def test_build_request_carries_source(self):
        service = _make_service()

        request = service.build_request("BTC_USD")

        assert request.ticker_symbol == "BTC_USD"
        assert request.data_source.source_type == BacktestDataSourceType.CSV
        assert request.data_source.path == "/data"
        assert request.start_time is None
        assert request.end_time is None
        assert request.initial_balance == Decimal("10000.0")

    def test_build_request_with_market_data_source(self):
        service = _make_service()

        request = service.build_request("BTC_USD", source_type=BacktestDataSourceType.MARKET_DATA)

        assert request.data_source.source_type == BacktestDataSourceType.MARKET_DATA
        assert request.data_source.path is None

    def test_run_is_canonical_and_stores_session(self):
        runner = Mock()
        result = object()
        runner.run_session.return_value = result
        service = _make_service(runner=runner)

        request = service.build_request("BTC_USD")
        out = service.run(request)

        assert out is result
        runner.run_session.assert_called_once()
        session = runner.run_session.call_args[0][0]
        assert session.request == request
        assert service.get(session.id).request == request
        assert service.result(session.id) is result

    def test_run_persists_to_database_when_db_manager_provided(self):
        runner = Mock()
        result = Mock()
        result.initial_balance = Decimal("10000.0")
        result.final_equity = Decimal("10500.0")
        result.portfolio_snapshots = []
        result.fills = []
        result.orders = []
        result.market_series = []
        runner.run_session.return_value = result

        db_manager = MagicMock()
        uow = MagicMock()
        repo = MagicMock()
        db_manager.get_unit_of_work.return_value.__enter__.return_value = uow
        uow.get_repository.return_value = repo

        source = BacktestDataSourceRequest(source_type=BacktestDataSourceType.CSV, path="/data")
        service = BacktestService(
            runner=runner,
            data_source_request=source,
            initial_balance=Decimal("10000.0"),
            execution=ExecutionConfiguration(),
            db_manager=db_manager,
        )

        request = service.build_request("BTC_USD")
        out = service.run(request)

        assert out is result
        repo.save_session.assert_called_once()
        repo.save_result.assert_called_once()

    def test_get_and_result_fall_back_to_database(self):
        db_manager = MagicMock()
        uow = MagicMock()
        repo = MagicMock()
        db_manager.get_unit_of_work.return_value.__enter__.return_value = uow
        uow.get_repository.return_value = repo

        db_session = Mock()
        db_result = Mock()
        repo.get_session.return_value = db_session
        repo.get_result.return_value = db_result
        repo.list_sessions.return_value = [db_session]

        source = BacktestDataSourceRequest(source_type=BacktestDataSourceType.CSV, path="/data")
        service = BacktestService(
            runner=Mock(),
            data_source_request=source,
            initial_balance=Decimal("10000.0"),
            execution=ExecutionConfiguration(),
            db_manager=db_manager,
        )

        assert service.get("bt_db_123") is db_session
        assert service.result("bt_db_123") is db_result
        assert service.list_sessions() == [db_session]

    def test_alpaca_build_request_and_run_validate_asset_venue(self) -> None:
        crypto_runner = Mock()
        crypto_runner.configured_exchange_for.return_value = "CRYPTO_DOT_COM"
        crypto_service = _make_service(runner=crypto_runner)

        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            crypto_service.build_request(
                "BTC_USD", source_type=BacktestDataSourceType.ALPACA
            )

        raw_request = BacktestRequest(
            ticker_symbol="BTC_USD",
            data_source=BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA
            ),
        )
        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            crypto_service.run(raw_request)
        crypto_runner.run_session.assert_not_called()

        alpaca_runner = Mock()
        alpaca_runner.configured_exchange_for.return_value = "ALPACA"
        alpaca_service = _make_service(runner=alpaca_runner)

        req = alpaca_service.build_request(
            "AAPL_USD", source_type=BacktestDataSourceType.ALPACA
        )
        assert req.data_source.source_type == BacktestDataSourceType.ALPACA
        assert req.data_source.exchange == "ALPACA"
        assert req.expected_exchange == "ALPACA"
