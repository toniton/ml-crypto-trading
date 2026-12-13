from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.vcs.application.service import VCSService


@pytest.fixture
def mock_db_manager():
    engine = create_engine("sqlite:///:memory:")
    SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    db_mgr = SqlAlchemyDatabaseManager()
    db_mgr.engine = engine
    db_mgr._session_factory = session_factory

    return db_mgr


def test_vcs_diff_between_commits(mock_db_manager):
    vcs = VCSService(mock_db_manager)

    config_v1 = {
        "dynamic_quantity": "10",
        "assets": [
            {
                "base_ticker_symbol": "CRO",
                "quote_ticker_symbol": "USD",
                "schedule": 1,
                "consensus": {"buy": 1.3, "sell": 0.5},
                "guard_config": {"drawdown_limit": 0.1},
                "strategies": [
                    {"name": "RsiOversoldBuy", "action": "BUY", "enabled": True}
                ],
            }
        ],
    }

    config_v2 = {
        "dynamic_quantity": "20",
        "assets": [
            {
                "base_ticker_symbol": "CRO",
                "quote_ticker_symbol": "USD",
                "schedule": 2,
                "consensus": {"buy": 1.15, "sell": 0.5},
                "guard_config": {"drawdown_limit": 0.15},
                "strategies": [
                    {"name": "RsiOversoldBuy", "action": "BUY", "enabled": False},
                    {"name": "MacdCross", "action": "BUY", "enabled": True},
                ],
            },
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "schedule": 1,
            },
        ],
    }

    c1 = vcs.commit(config_v1, author="test", message="Base commit", ref="HEAD")
    c2 = vcs.commit(config_v2, author="test", message="Update CRO and add BTC", ref="HEAD")

    diff = vcs.diff(c1.hash, c2.hash)
    paths = {ch.path: ch for ch in diff}

    assert "dynamic_quantity" in paths
    assert paths["dynamic_quantity"].old_value == "10"
    assert paths["dynamic_quantity"].new_value == "20"

    assert "assets.CRO_USD.schedule" in paths
    assert paths["assets.CRO_USD.schedule"].old_value == 1
    assert paths["assets.CRO_USD.schedule"].new_value == 2

    assert "assets.CRO_USD.consensus.buy" in paths
    assert paths["assets.CRO_USD.consensus.buy"].old_value == 1.3
    assert paths["assets.CRO_USD.consensus.buy"].new_value == 1.15

    assert "assets.CRO_USD.guard_config.drawdown_limit" in paths
    assert paths["assets.CRO_USD.guard_config.drawdown_limit"].old_value == 0.1
    assert paths["assets.CRO_USD.guard_config.drawdown_limit"].new_value == 0.15

    assert "assets.CRO_USD.strategies.RsiOversoldBuy.enabled" in paths
    assert paths["assets.CRO_USD.strategies.RsiOversoldBuy.enabled"].old_value is True
    assert paths["assets.CRO_USD.strategies.RsiOversoldBuy.enabled"].new_value is False

    assert "assets.CRO_USD.strategies.MacdCross" in paths
    assert paths["assets.CRO_USD.strategies.MacdCross"].operation == "add"
    assert paths["assets.CRO_USD.strategies.MacdCross"].old_value is None
    assert paths["assets.CRO_USD.strategies.MacdCross"].new_value["name"] == "MacdCross"

    assert "assets.BTC_USD" in paths
    assert paths["assets.BTC_USD"].old_value is None
    assert paths["assets.BTC_USD"].new_value["base_ticker_symbol"] == "BTC"


def test_vcs_diff_portfolio_and_overrides(mock_db_manager):
    vcs = VCSService(mock_db_manager)

    config_v1 = {
        "portfolio": {
            "exposure": {
                "max_total_exposure_pct": 0.8,
                "max_asset_exposure_pct": 0.25,
            },
            "guards": {
                "min_quote_reserve_pct": 0.1,
            },
        },
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "portfolio": {
                    "max_asset_exposure_pct": 0.3,
                },
            }
        ],
    }

    config_v2 = {
        "portfolio": {
            "exposure": {
                "max_total_exposure_pct": 0.75,
                "max_asset_exposure_pct": 0.25,
            },
            "guards": {
                "min_quote_reserve_pct": 0.15,
            },
        },
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "portfolio": {
                    "max_asset_exposure_pct": 0.35,
                },
            }
        ],
    }

    c1 = vcs.commit(config_v1, author="test", message="Base commit", ref="HEAD")
    c2 = vcs.commit(config_v2, author="test", message="Update portfolio", ref="HEAD")

    diff = vcs.diff(c1.hash, c2.hash)
    paths = {ch.path: ch for ch in diff}

    assert "portfolio.exposure.max_total_exposure_pct" in paths
    assert paths["portfolio.exposure.max_total_exposure_pct"].old_value == 0.8
    assert paths["portfolio.exposure.max_total_exposure_pct"].new_value == 0.75

    assert "portfolio.guards.min_quote_reserve_pct" in paths
    assert paths["portfolio.guards.min_quote_reserve_pct"].old_value == 0.1
    assert paths["portfolio.guards.min_quote_reserve_pct"].new_value == 0.15

    assert "assets.BTC_USD.portfolio.max_asset_exposure_pct" in paths
    assert paths["assets.BTC_USD.portfolio.max_asset_exposure_pct"].old_value == 0.3
    assert paths["assets.BTC_USD.portfolio.max_asset_exposure_pct"].new_value == 0.35


def test_vcs_diff_strategy_add_and_remove_operations(mock_db_manager):
    vcs = VCSService(mock_db_manager)

    config_v1 = {
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "strategies": [
                    {"name": "RsiOversoldBuy", "action": "BUY", "enabled": True},
                    {"name": "LegacySell", "action": "SELL", "enabled": True},
                ],
            }
        ],
    }

    config_v2 = {
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "strategies": [
                    {"name": "RsiOversoldBuy", "action": "BUY", "enabled": True},
                    {"name": "TrendFollowingBuy", "action": "BUY", "enabled": True},
                ],
            }
        ],
    }

    c1 = vcs.commit(config_v1, author="test", message="v1", ref="HEAD")
    c2 = vcs.commit(config_v2, author="test", message="v2", ref="HEAD")

    diff = vcs.diff(c1.hash, c2.hash)
    paths = {ch.path: ch for ch in diff}

    assert paths["assets.BTC_USD.strategies.TrendFollowingBuy"].operation == "add"
    assert paths["assets.BTC_USD.strategies.TrendFollowingBuy"].old_value is None
    assert paths["assets.BTC_USD.strategies.TrendFollowingBuy"].new_value["name"] == "TrendFollowingBuy"

    assert paths["assets.BTC_USD.strategies.LegacySell"].operation == "remove"
    assert paths["assets.BTC_USD.strategies.LegacySell"].old_value["name"] == "LegacySell"
    assert paths["assets.BTC_USD.strategies.LegacySell"].new_value is None


def test_vcs_diff_unnamed_static_strategy_uses_class_name_key(mock_db_manager):
    vcs = VCSService(mock_db_manager)

    config_v1 = {
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "strategies": [
                    {
                        "type": "STATIC",
                        "class_name": "SellProfitTakingStrategy",
                        "action": "SELL",
                        "enabled": True,
                    }
                ],
            }
        ],
    }

    config_v2 = {
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "strategies": [
                    {
                        "type": "STATIC",
                        "class_name": "HammerAccumulationStrategy",
                        "action": "BUY",
                        "enabled": True,
                    }
                ],
            }
        ],
    }

    c1 = vcs.commit(config_v1, author="test", message="v1", ref="HEAD")
    c2 = vcs.commit(config_v2, author="test", message="v2", ref="HEAD")

    diff = vcs.diff(c1.hash, c2.hash)
    paths = {ch.path: ch for ch in diff}

    assert paths["assets.BTC_USD.strategies.HammerAccumulationStrategy"].operation == "add"
    assert paths["assets.BTC_USD.strategies.SellProfitTakingStrategy"].operation == "remove"


def test_vcs_diff_normalizes_camel_case_portfolio_keys_to_snake_case(mock_db_manager):
    vcs = VCSService(mock_db_manager)

    config_camel_v1 = {
        "portfolio": {
            "exposure": {"maxTotal": 0.8},
            "guard": {"maxDailyLoss": 0.05},
        },
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "portfolio": {
                    "exposure": {"maxPerAsset": 0.30},
                },
            }
        ],
    }

    config_camel_v2 = {
        "portfolio": {
            "exposure": {"maxTotal": 0.65},
            "guard": {"maxDailyLoss": 0.05},
        },
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "portfolio": {
                    "exposure": {"maxPerAsset": 0.25},
                },
            }
        ],
    }

    config_snake_equivalent = {
        "portfolio": {
            "exposure": {"max_total": 0.8},
            "guard": {"max_daily_loss": 0.05},
        },
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "portfolio": {
                    "exposure": {"max_per_asset": 0.30},
                },
            }
        ],
    }

    c1 = vcs.commit(config_camel_v1, author="test", message="camel v1", ref="HEAD")
    c2 = vcs.commit(config_camel_v2, author="test", message="camel v2", ref="HEAD")
    diff = vcs.diff(c1.hash, c2.hash)
    paths = {ch.path: ch for ch in diff}

    assert "portfolio.exposure.max_total" in paths
    assert paths["portfolio.exposure.max_total"].old_value == 0.8
    assert paths["portfolio.exposure.max_total"].new_value == 0.65
    assert "portfolio.exposure.maxTotal" not in paths

    assert "assets.BTC_USD.portfolio.exposure.max_per_asset" in paths
    assert paths["assets.BTC_USD.portfolio.exposure.max_per_asset"].old_value == 0.30
    assert paths["assets.BTC_USD.portfolio.exposure.max_per_asset"].new_value == 0.25
    assert "assets.BTC_USD.portfolio.exposure.maxPerAsset" not in paths

    assert vcs.compute_config_diff(config_camel_v1, config_snake_equivalent) == []
