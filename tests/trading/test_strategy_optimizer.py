from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from api.interfaces.evidence_proposal import EvidenceStatus, ProposalRecommendation
from api.interfaces.trade import Trade
from src.configuration.strategy_config import StrategyConfig, StrategyType
from src.core.weekday import Weekday
from src.proposals.optimizer_proposal_builder import OptimizerProposalBuilder
from src.trading.analytics.strategy_optimizer import (
    StrategyOptimizer,
)
from src.trading.regimes.market_regime import MarketRegime


def _make_trade(
        entry_price: Decimal = Decimal("100"),
        exit_price: Decimal = Decimal("110"),
        quantity: Decimal = Decimal("10"),
        fees: Decimal = Decimal("2"),
        slippage: Decimal = Decimal("0"),
        entry_timestamp: float = 1781085600.0,  # 2026-06-10 10:00:00 UTC (Wednesday 12:00 Stockholm)
        winning_strategy: str = "Momentum",
        entry_strategy_attributions: dict[str, float] | None = None,
        entry_regime: str | None = None,
        exit_regime: str | None = None,
) -> Trade:
    return Trade.create(
        ticker_symbol="BTC_USD",
        entry_order_uuid="e-1",
        exit_order_uuid="x-1",
        entry_price=entry_price,
        exit_price=exit_price,
        quantity=quantity,
        entry_fee=fees / Decimal("2"),
        exit_fee=fees / Decimal("2"),
        entry_timestamp=entry_timestamp,
        exit_timestamp=entry_timestamp + 600.0,
        slippage=slippage,
        winning_strategy=winning_strategy,
        entry_strategy_attributions=entry_strategy_attributions or {winning_strategy: 1.0},
        entry_regime=entry_regime,
        exit_regime=exit_regime,
    )


def test_calibrate_strategy_weights_increases_high_performer():
    # StratA has 5 winning trades (high win rate & PF)
    # StratB has 5 losing trades
    trades = []
    for i in range(5):
        t_win = _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 0.5, "StratB": 0.5},
            entry_timestamp=1781085600.0 + i * 3600,
        )
        trades.append(t_win)

    for i in range(5):
        t_loss = _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("80"),
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=1781085600.0 + (i + 5) * 3600,
        )
        trades.append(t_loss)

    current_weights = {"StratA": 1.0, "StratB": 1.0}
    recs = StrategyOptimizer.calibrate_strategy_weights(trades, current_weights)

    rec_map = {r.strategy_name: r for r in recs}
    assert "StratA" in rec_map
    assert "StratB" in rec_map
    assert rec_map["StratA"].recommended_weight > 1.0
    assert rec_map["StratB"].recommended_weight < 1.0
    assert rec_map["StratA"].win_rate_pct == 100.0


def test_profile_hourly_profitability():
    # Wednesday 10:00 UTC is Wednesday 12:00 in Stockholm (UTC+2 in summer)
    t1 = _make_trade(
        entry_timestamp=datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("110"),
    )
    t2 = _make_trade(
        entry_timestamp=datetime(2026, 6, 10, 10, 30, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("115"),
    )

    profiles = StrategyOptimizer.profile_hourly_profitability([t1, t2], timezone_str="Europe/Stockholm")
    assert len(profiles) == 1
    assert profiles[0].weekday == Weekday.WEDNESDAY
    assert profiles[0].hour == 12
    assert profiles[0].total_trades == 2
    assert profiles[0].winning_trades == 2
    assert profiles[0].win_rate_pct == 100.0


def test_optimize_trading_windows_finds_contiguous_blocks():
    # Trades across Wed 10:00, 11:00, 12:00 UTC (12:00, 13:00, 14:00 Stockholm)
    trades = [
        _make_trade(
            entry_timestamp=datetime(2026, 6, 10, h, 0, 0, tzinfo=timezone.utc).timestamp(),
            entry_price=Decimal("100"),
            exit_price=Decimal("110"),
        )
        for h in [10, 11, 12]
    ]

    windows = StrategyOptimizer.optimize_trading_windows(
        trades,
        timezone_str="Europe/Stockholm",
        min_trades=1,
    )

    assert len(windows) == 1
    w = windows[0]
    assert w.days == [Weekday.WEDNESDAY]
    assert w.start_time.hour == 12
    assert w.end_time.hour == 15  # 12:00 to 15:00 contiguous (12, 13, 14 inclusive)


def test_detect_strategy_redundancies():
    # StratA and StratB always vote together (100% agreement)
    trades = [
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 0.5, "StratB": 0.5},
            entry_timestamp=1781085600.0 + i * 1000,
        )
        for i in range(4)
    ]

    redundancies = StrategyOptimizer.detect_strategy_redundancies(trades, agreement_threshold=0.85)
    assert redundancies[0].strategy_a == "StratA"
    assert redundancies[0].strategy_b == "StratB"
    assert redundancies[0].agreement_rate_pct == 100.0
    assert redundancies[0].aligned_decisions == 4
    assert "Investigate signal overlap" in redundancies[0].recommendation


def test_detect_strategy_redundancies_skips_small_sample_size():
    trade = _make_trade(
        winning_strategy="StratA",
        entry_strategy_attributions={"StratA": 0.5, "StratB": 0.5},
    )
    redundancies = StrategyOptimizer.detect_strategy_redundancies([trade], min_sample_size=2)
    assert not redundancies


def test_generate_optimization_proposal():
    trades = [
        _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
            winning_strategy="TrendA",
            entry_strategy_attributions={"TrendA": 1.0},
            entry_timestamp=datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp() + i * 60,
        )
        for i in range(4)
    ]

    current_config = {
        "strategies": [
            {
                "name": "TrendA",
                "weight": 1.0,
                "schedule": {"timezone": "UTC", "windows": []},
            }
        ]
    }

    proposal = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=trades,
        timezone_str="UTC",
    )

    assert len(proposal.changes) > 0
    paths = [c.path for c in proposal.changes]
    assert any("assets.BTC_USD.strategies.TrendA" in p for p in paths)
    assert "Autonomous calibration" in proposal.summary


def test_profile_hourly_profitability_defaults_to_utc():
    t = _make_trade(
        entry_timestamp=datetime(2026, 6, 10, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("110"),
    )
    profiles = StrategyOptimizer.profile_hourly_profitability([t])
    assert len(profiles) == 1
    assert profiles[0].hour == 14  # Unaltered UTC hour


def test_optimize_trading_windows_enforces_strict_sample_size():
    # 1 profitable trade should NOT qualify when min_trades=2
    t = _make_trade(
        entry_timestamp=datetime(2026, 6, 10, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("110"),
    )
    windows = StrategyOptimizer.optimize_trading_windows([t], min_trades=2)
    assert len(windows) == 0


def test_optimize_strategy_trading_windows():
    # StratA has 2 winning trades at 10:00 UTC; StratB has 2 losing trades at 14:00 UTC
    t1 = _make_trade(
        winning_strategy="StratA",
        entry_strategy_attributions={"StratA": 1.0},
        entry_timestamp=datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("110"),
    )
    t2 = _make_trade(
        winning_strategy="StratA",
        entry_strategy_attributions={"StratA": 1.0},
        entry_timestamp=datetime(2026, 6, 10, 10, 30, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("115"),
    )
    t3 = _make_trade(
        winning_strategy="StratB",
        entry_strategy_attributions={"StratB": 1.0},
        entry_timestamp=datetime(2026, 6, 10, 14, 0, 0, tzinfo=timezone.utc).timestamp(),
        entry_price=Decimal("100"),
        exit_price=Decimal("90"),
    )

    windows_a = StrategyOptimizer.optimize_strategy_trading_windows(
        [t1, t2, t3],
        strategy_name="StratA",
        min_trades=2,
    )
    windows_b = StrategyOptimizer.optimize_strategy_trading_windows(
        [t1, t2, t3],
        strategy_name="StratB",
        min_trades=2,
    )

    assert len(windows_a) == 1
    assert windows_a[0].start_time.hour == 10
    assert len(windows_b) == 0


def test_generate_optimization_proposal_suppresses_unchanged_schedule_and_binds_commit():
    trades = [
        _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
            winning_strategy="TrendA",
            entry_strategy_attributions={"TrendA": 1.0},
            entry_timestamp=datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp() + i * 3600,
        )
        for i in range(4)
    ]

    discovered_windows = StrategyOptimizer.optimize_trading_windows(trades)
    current_windows_payload = [
        {
            "days": [d.value for d in w.days],
            "start_time": w.start_time.strftime("%H:%M:%S"),
            "end_time": w.end_time.strftime("%H:%M:%S"),
        }
        for w in discovered_windows
    ]

    # Pre-configure TrendA with the exact discovered windows
    current_config = {
        "strategies": [
            {
                "name": "TrendA",
                "weight": 1.0,
                "schedule": {"timezone": "UTC", "windows": current_windows_payload},
            }
        ]
    }

    proposal = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=trades,
        base_commit_hash="commit-abc-123",
    )

    assert proposal.base_commit_hash == "commit-abc-123"
    schedule_changes = [c for c in proposal.changes if "schedule.windows" in c.path]
    # Since existing schedule equals discovered windows, no schedule change diff should be emitted
    assert len(schedule_changes) == 0


def test_strategy_schedule_without_evidence_is_not_given_asset_windows_by_default():
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = [
        _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
            winning_strategy="TrendA",
            entry_strategy_attributions={"TrendA": 1.0},
            entry_timestamp=base_ts + i * 60,
        )
        for i in range(4)
    ]

    current_config = {
        "strategies": [
            {
                "name": "TrendA",
                "weight": 1.0,
                "schedule": {"timezone": "UTC", "windows": []},
            },
            {
                "name": "TrendB_NoEvidence",
                "weight": 1.0,
                "schedule": {"timezone": "UTC", "windows": []},
            },
        ]
    }

    # Default: allow_asset_fallback is False
    proposal = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=trades,
        allow_asset_fallback=False,
    )

    sched_changes = [c for c in proposal.changes if "schedule.windows" in c.path]
    # TrendA has evidence and gets a schedule change
    assert any("TrendA" in c.path for c in sched_changes)
    # TrendB has NO evidence and should NOT receive a fabricated schedule
    assert not any("TrendB_NoEvidence" in c.path for c in sched_changes)

    # When explicit fallback is enabled, TrendB receives the fallback
    fallback_prop = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=trades,
        allow_asset_fallback=True,
    )
    fallback_changes = [c for c in fallback_prop.changes if "schedule.windows" in c.path]
    trend_b_change = next(c for c in fallback_changes if "TrendB_NoEvidence" in c.path)
    assert "Applied aggregate asset-level trading windows fallback" in trend_b_change.reason


def test_calibrate_strategy_weights_uncertainty_and_shrinkage():
    # StratA has 4 winning trades (LOW confidence < 5)
    # StratB has 25 losing trades across 5 independent days (HIGH confidence >= 20 and >= 3 windows)
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = []
    for i in range(4):
        trades.append(_make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + i * 60,
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
        ))
    for i in range(25):
        day_offset = (i % 5) * 86400
        trades.append(_make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + day_offset + (i + 10) * 60,
            entry_price=Decimal("100"),
            exit_price=Decimal("90"),
        ))

    recs = StrategyOptimizer.calibrate_strategy_weights(trades, {"StratA": 1.0, "StratB": 1.0})
    rec_map = {r.strategy_name: r for r in recs}

    assert rec_map["StratA"].confidence_level == "LOW"
    assert rec_map["StratA"].evidence_status == "INSUFFICIENT"
    assert rec_map["StratA"].sample_margin_of_error_pct >= 0.0
    # StratA ratio is shrunk because total_trades < 10
    assert rec_map["StratA"].recommended_weight > 1.0

    assert rec_map["StratB"].confidence_level == "HIGH"
    assert rec_map["StratB"].evidence_status == "SUFFICIENT"
    assert rec_map["StratB"].independent_windows == 5
    assert rec_map["StratB"].total_trades == 25


def test_calibrate_strategy_weights_marks_clustered_single_window_insufficient():
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = [
        _make_trade(
            winning_strategy="BurstStrat",
            entry_strategy_attributions={"BurstStrat": 1.0},
            entry_timestamp=base_ts + i * 60,
            entry_price=Decimal("100"),
            exit_price=Decimal("115"),
        )
        for i in range(25)
    ]

    recs = StrategyOptimizer.calibrate_strategy_weights(trades, {"BurstStrat": 1.0})
    assert len(recs) == 1
    assert recs[0].total_trades == 25
    assert recs[0].independent_windows == 1
    assert recs[0].confidence_level == "LOW"
    assert recs[0].evidence_status == "INSUFFICIENT"


def test_evaluate_split_sample_baseline_demonstrates_improvement():
    # 10 trades chronologically. StratA (good) and StratB (poor)
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = []
    for i in range(10):
        if i % 2 == 0:
            trades.append(_make_trade(
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + i * 3600,
                entry_price=Decimal("100"),
                exit_price=Decimal("130"),
            ))
        else:
            trades.append(_make_trade(
                winning_strategy="StratB",
                entry_strategy_attributions={"StratB": 1.0},
                entry_timestamp=base_ts + i * 3600,
                entry_price=Decimal("100"),
                exit_price=Decimal("70"),
            ))

    current_weights = {"StratA": 1.0, "StratB": 1.0}
    proposed_weights = {"StratA": 1.8, "StratB": 0.2}

    res = StrategyOptimizer.evaluate_split_sample_baseline(
        trades=trades,
        current_weights=current_weights,
        proposed_weights=proposed_weights,
        train_ratio=0.7,
    )

    assert res is not None
    assert res.in_sample_trades_count == 7
    assert res.out_of_sample_trades_count == 3
    assert res.demonstrates_improvement is True
    assert res.pnl_delta > Decimal(0)
    assert "demonstrated out-of-sample outperformance" in res.verdict


def test_evaluate_split_sample_baseline_detects_underperformance():
    # 1. Direct evaluation when proposed weights underperform
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = []
    for i in range(10):
        if i % 2 == 0:
            trades.append(_make_trade(
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + i * 3600,
                entry_price=Decimal("100"),
                exit_price=Decimal("130"),
            ))
        else:
            trades.append(_make_trade(
                winning_strategy="StratB",
                entry_strategy_attributions={"StratB": 1.0},
                entry_timestamp=base_ts + i * 3600,
                entry_price=Decimal("100"),
                exit_price=Decimal("70"),
            ))

    current_weights = {"StratA": 1.0, "StratB": 1.0}
    bad_proposed_weights = {"StratA": 0.2, "StratB": 1.8}

    res = StrategyOptimizer.evaluate_split_sample_baseline(
        trades=trades,
        current_weights=current_weights,
        proposed_weights=bad_proposed_weights,
        train_ratio=0.7,
    )

    assert res is not None
    assert res.demonstrates_improvement is False
    assert res.pnl_delta < Decimal(0)
    assert "underperformed unchanged baseline" in res.verdict

    # 2. Walk-forward regime shift: in-sample StratA wins; out-of-sample StratA suffers severe losses
    regime_shift_trades = []
    # Trades 0..6 (in-sample 70%): StratA wins, StratB loses
    for i in range(7):
        regime_shift_trades.append(_make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + i * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("130"),
        ))
        regime_shift_trades.append(_make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + i * 3600 + 1800,
            entry_price=Decimal("100"),
            exit_price=Decimal("80"),
        ))
    # Trades 7..9 (out-of-sample 30%): StratA suffers massive losses, StratB wins
    for i in range(7, 10):
        regime_shift_trades.append(_make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + i * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("40"),
        ))
        regime_shift_trades.append(_make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + i * 3600 + 1800,
            entry_price=Decimal("100"),
            exit_price=Decimal("140"),
        ))

    current_config = {
        "strategies": [
            {"name": "StratA", "weight": 1.0},
            {"name": "StratB", "weight": 1.0},
        ]
    }
    proposal = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=regime_shift_trades,
    )
    assert any("Out-of-sample validation caution" in r for r in proposal.risks or [])


def test_changing_held_out_outcomes_does_not_alter_candidate_calibration():
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    in_sample_trades = []
    for i in range(7):
        in_sample_trades.append(
            _make_trade(
                winning_strategy="StratA" if i % 2 == 0 else "StratB",
                entry_strategy_attributions={"StratA": 1.0} if i % 2 == 0 else {"StratB": 1.0},
                entry_timestamp=base_ts + i * 3600,
                entry_price=Decimal("100"),
                exit_price=Decimal("130") if i % 2 == 0 else Decimal("80"),
            )
        )

    held_out_winning = [
        _make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + (7 + j) * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("200"),
        )
        for j in range(3)
    ]
    held_out_losing = [
        _make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + (7 + j) * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("20"),
        )
        for j in range(3)
    ]

    current_config = {
        "strategies": [
            {"name": "StratA", "weight": 1.0, "schedule": {"timezone": "UTC", "windows": []}},
            {"name": "StratB", "weight": 1.0, "schedule": {"timezone": "UTC", "windows": []}},
        ]
    }

    prop_a = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=in_sample_trades + held_out_winning,
        train_ratio=0.7,
    )
    prop_b = StrategyOptimizer.generate_optimization_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=current_config,
        trades=in_sample_trades + held_out_losing,
        train_ratio=0.7,
    )

    assert prop_a.changes == prop_b.changes


def test_candidate_schedule_and_weight_changes_evaluated_together_out_of_sample():
    # In-sample: StratA wins at 10:00 UTC; out-of-sample has a StratA loss at 18:00 UTC (outside 10:00 window)
    wed_10 = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    wed_18 = datetime(2026, 6, 10, 18, 0, 0, tzinfo=timezone.utc).timestamp()

    trades = [
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=wed_10 + i * 60,
            entry_price=Decimal("100"),
            exit_price=Decimal("125"),
        )
        for i in range(7)
    ]
    # Out-of-sample: 1 win at 10:15 UTC, 2 losses at 18:00 UTC (outside discovered 10:00-11:00 window)
    trades.append(
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=wed_10 + 900,
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
        )
    )
    for j in range(2):
        trades.append(
            _make_trade(
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=wed_18 + j * 60,
                entry_price=Decimal("100"),
                exit_price=Decimal("60"),
            )
        )

    windows = StrategyOptimizer.optimize_strategy_trading_windows(trades[:7], "StratA")
    res = StrategyOptimizer.evaluate_split_sample_baseline(
        trades=trades,
        current_weights={"StratA": 1.0},
        proposed_weights={"StratA": 1.0},
        train_ratio=0.7,
        strategy_windows={"StratA": windows},
        timezone_str="UTC",
    )

    assert res is not None
    assert res.baseline_metrics.trades_count == 3
    assert res.proposed_metrics.trades_count == 1
    assert res.proposed_metrics.net_pnl > res.baseline_metrics.net_pnl


def test_candidate_earns_more_but_materially_higher_drawdown_rejects_improvement():
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    in_sample = [
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + i * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("110"),
        )
        for i in range(7)
    ]
    # Out-of-sample: StratA has a huge win (+100), then a huge drawdown (-90), whereas StratB is steady (+10, -2)
    oos = [
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + 8 * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("125"),
        ),
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + 9 * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("82"),
        ),
        _make_trade(
            winning_strategy="StratB",
            entry_strategy_attributions={"StratB": 1.0},
            entry_timestamp=base_ts + 10 * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("102"),
        ),
    ]

    res = StrategyOptimizer.evaluate_split_sample_baseline(
        trades=in_sample + oos,
        current_weights={"StratA": 1.0, "StratB": 1.0},
        proposed_weights={"StratA": 2.0, "StratB": 0.1},
        train_ratio=0.7,
    )
    assert res is not None
    assert res.pnl_delta > Decimal(0)
    assert res.drawdown_delta > Decimal(0)
    assert res.risk_increased is True
    assert res.demonstrates_improvement is False
    assert "materially increased max drawdown" in res.verdict


def test_optimizer_proposal_builder_builds_typed_evidence_proposal():
    base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    trades = [
        _make_trade(
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts + i * 3600,
            entry_price=Decimal("100"),
            exit_price=Decimal("120") if i < 7 else Decimal("70"),
        )
        for i in range(10)
    ]
    trades.extend(
        [
            _make_trade(
                winning_strategy="StratB",
                entry_strategy_attributions={"StratB": 1.0},
                entry_timestamp=base_ts + i * 3600 + 1800,
                entry_price=Decimal("100"),
                exit_price=Decimal("85") if i < 7 else Decimal("135"),
            )
            for i in range(10)
        ]
    )
    cfg = {
        "strategies": [
            {"name": "StratA", "weight": 1.0},
            {"name": "StratB", "weight": 1.0},
        ]
    }
    _, evidence_prop = OptimizerProposalBuilder.build_evidence_proposal(
        ticker_symbol="BTC_USD",
        current_asset_config=cfg,
        trades=trades,
        base_commit_hash="commit-123",
    )
    assert evidence_prop.baseline_commit == "commit-123"
    assert evidence_prop.recommendation == ProposalRecommendation.INSUFFICIENT_EVIDENCE
    assert evidence_prop.evidence_status == EvidenceStatus.INSUFFICIENT
    assert not evidence_prop.comparability.is_comparable
    assert evidence_prop.sample_size.statistical_unit == "trades"
    assert evidence_prop.sample_size.regimes_covered == []
    assert evidence_prop.sample_size.calendar_days_observed >= 1
    assert evidence_prop.sample_size.is_heuristic is True
    assert evidence_prop.risk_changes.max_drawdown_pct_delta is not None


def _make_regime_trades(
        strategy_name: str,
        regime: str,
        wins: int,
        losses: int,
        start_ts: float,
) -> list[Trade]:
    trades: list[Trade] = []
    for idx in range(wins):
        trades.append(
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120"),
                winning_strategy=strategy_name,
                entry_strategy_attributions={strategy_name: 1.0},
                entry_timestamp=start_ts + idx * 1800,
                entry_regime=regime,
            )
        )
    for idx in range(losses):
        trades.append(
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("80"),
                winning_strategy=strategy_name,
                entry_strategy_attributions={strategy_name: 1.0},
                entry_timestamp=start_ts + (wins + idx) * 1800,
                entry_regime=regime,
            )
        )
    return trades


class TestBuildRegimeChanges:
    def test_ignores_regimes_below_min_trades_threshold(self):
        base_ts = 1781085600.0
        # 4 losing trades < min_trades_per_regime=5: must neither tune weight nor disallow regime.
        trades = _make_regime_trades("StratA", MarketRegime.ILLIQUID.value, wins=0, losses=4, start_ts=base_ts)
        strategies = [{"name": "StratA", "weight": 2.0}]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        assert not changes

    @staticmethod
    def _build_threshold_trades() -> list[Trade]:
        base_ts = 1781085600.0
        trades: list[Trade] = []
        # Profitable (4/5 = 80% WR, positive PnL) -> boost (2.0 * 1.25 = 2.5)
        trades.extend(
            _make_regime_trades("StratA", MarketRegime.TRENDING_UP.value, wins=4, losses=1, start_ts=base_ts)
        )
        # Dampened loss (3/5 = 60% WR >= 40%, net PnL < 0) -> dampen (2.0 * 0.5 = 1.0)
        for idx in range(5):
            is_win = idx < 3
            trades.append(
                _make_trade(
                    entry_price=Decimal("100"),
                    exit_price=Decimal("105") if is_win else Decimal("85"),
                    fees=Decimal("20"),
                    winning_strategy="StratA",
                    entry_strategy_attributions={"StratA": 1.0},
                    entry_timestamp=base_ts + 20_000 + idx * 1800,
                    entry_regime=MarketRegime.LOW_VOLATILITY.value,
                )
            )
        # Flat/neutral PnL (exit=100.2, fees=2 -> net=0) -> no weight change
        for idx in range(5):
            trades.append(
                _make_trade(
                    entry_price=Decimal("100"),
                    exit_price=Decimal("100.2"),
                    fees=Decimal("2"),
                    winning_strategy="StratA",
                    entry_strategy_attributions={"StratA": 1.0},
                    entry_timestamp=base_ts + 40_000 + idx * 1800,
                    entry_regime=MarketRegime.NORMAL.value,
                )
            )
        # Severe loss (1/5 = 20% WR < 40%, negative PnL) -> weight 0.0 (and excluded when explicit allow-list exists)
        trades.extend(
            _make_regime_trades(
                "StratA", MarketRegime.TRENDING_DOWN.value, wins=1, losses=4, start_ts=base_ts + 60_000
            )
        )
        return trades

    def test_unrestricted_strategy_calibrates_weights_without_forcing_allowed_regimes(self):
        trades = self._build_threshold_trades()
        existing_weights = {MarketRegime.EXTREME.value: 0.25}
        strategies = [
            {
                "name": "StratA",
                "weight": 2.0,
                "regime_weights": existing_weights,
                "allowed_regimes": None,
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        by_path = {c.path: c for c in changes}
        weight_path = "assets.BTC_USD.strategies.StratA.regime_weights"
        allowed_path = "assets.BTC_USD.strategies.StratA.allowed_regimes"
        assert weight_path in by_path
        # Unrestricted strategies rely on weight=0.0 without restricting None/UNKNOWN regimes.
        assert allowed_path not in by_path

        new_weights = by_path[weight_path].new_value
        assert new_weights[MarketRegime.TRENDING_UP.value] == 2.5
        assert new_weights[MarketRegime.LOW_VOLATILITY.value] == 1.0
        assert new_weights[MarketRegime.TRENDING_DOWN.value] == 0.0
        assert new_weights[MarketRegime.EXTREME.value] == 0.25
        assert MarketRegime.NORMAL.value not in new_weights

    def test_restricted_strategy_emits_combined_weights_and_preserves_non_losing_regimes(self):
        trades = self._build_threshold_trades()
        strategies = [
            {
                "name": "StratA",
                "weight": 2.0,
                "regime_weights": {MarketRegime.EXTREME.value: 0.25},
                "allowed_regimes": [
                    MarketRegime.TRENDING_UP.value,
                    MarketRegime.LOW_VOLATILITY.value,
                    MarketRegime.NORMAL.value,
                    MarketRegime.RANGING.value,
                    MarketRegime.TRENDING_DOWN.value,
                ],
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        by_path = {c.path: c for c in changes}
        weight_path = "assets.BTC_USD.strategies.StratA.regime_weights"
        allowed_path = "assets.BTC_USD.strategies.StratA.allowed_regimes"
        assert weight_path in by_path
        assert allowed_path in by_path
        assert by_path[weight_path].new_value[MarketRegime.TRENDING_DOWN.value] == 0.0

        new_allowed = set(by_path[allowed_path].new_value)
        assert new_allowed == {
            MarketRegime.TRENDING_UP.value,
            MarketRegime.LOW_VOLATILITY.value,
            MarketRegime.NORMAL.value,
            MarketRegime.RANGING.value,
        }

    def test_restricted_strategy_keeps_allowlist_non_empty_when_all_allowed_regimes_lose(self):
        base_ts = 1781085600.0
        trades = _make_regime_trades(
            "StratA", MarketRegime.TRENDING_DOWN.value, wins=0, losses=5, start_ts=base_ts
        )
        strategies = [
            {
                "name": "StratA",
                "weight": 1.0,
                "allowed_regimes": [MarketRegime.TRENDING_DOWN.value],
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        by_path = {c.path: c for c in changes}
        assert "assets.BTC_USD.strategies.StratA.allowed_regimes" not in by_path
        assert (
            by_path["assets.BTC_USD.strategies.StratA.regime_weights"].new_value[
                MarketRegime.TRENDING_DOWN.value
            ]
            == 0.0
        )

    def test_existing_allowed_regimes_subset_removes_only_losing_and_avoids_noop(self):
        base_ts = 1781085600.0
        trades = _make_regime_trades(
            "StratA", MarketRegime.TRENDING_DOWN.value, wins=0, losses=5, start_ts=base_ts
        )
        strategies = [
            {
                "name": "StratA",
                "weight": 1.0,
                "allowed_regimes": [MarketRegime.TRENDING_UP.value, MarketRegime.TRENDING_DOWN.value],
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        allowed_change = next(
            c for c in changes if c.path == "assets.BTC_USD.strategies.StratA.allowed_regimes"
        )
        assert allowed_change.new_value == [MarketRegime.TRENDING_UP.value]

        # Re-running against already-updated config emits no duplicate changes.
        unchanged = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=[
                {
                    "name": "StratA",
                    "weight": 1.0,
                    "regime_weights": {MarketRegime.TRENDING_DOWN.value: 0.0},
                    "allowed_regimes": [MarketRegime.TRENDING_UP.value],
                }
            ],
            trades=trades,
            min_trades_per_regime=5,
        )
        assert not unchanged

    def test_oos_evaluation_applies_proposed_regime_weights(self):
        base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        # In-sample (10 trades, all at 10:00 UTC): 5 winning in TRENDING_UP, 5 losing in TRENDING_DOWN.
        in_sample = _make_regime_trades(
            "StratA", MarketRegime.TRENDING_UP.value, wins=5, losses=0, start_ts=base_ts
        ) + _make_regime_trades(
            "StratA", MarketRegime.TRENDING_DOWN.value, wins=0, losses=5, start_ts=base_ts + 20_000
        )
        # Keep timestamps in same hour (10:xx UTC) by spacing 60s so window optimization matches.
        for idx, trade in enumerate(in_sample):
            in_sample[idx] = _make_trade(
                entry_price=trade.entry_price,
                exit_price=trade.exit_price,
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + idx * 60,
                entry_regime=trade.entry_regime,
            )

        # Out-of-sample (last 4 trades): 2 wins in TRENDING_UP, 2 losses in TRENDING_DOWN.
        oos_trades = [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1000 + idx * 60,
                entry_regime=MarketRegime.TRENDING_UP.value,
            )
            for idx in range(2)
        ] + [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("80"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1200 + idx * 60,
                entry_regime=MarketRegime.TRENDING_DOWN.value,
            )
            for idx in range(2)
        ]

        cfg = {"strategies": [{"name": "StratA", "weight": 2.0, "allowed_regimes": None}]}
        _, _, baseline_eval = StrategyOptimizer.evaluate_candidate_diagnostics(
            current_asset_config=cfg,
            trades=in_sample + oos_trades,
            timezone_str="UTC",
            train_ratio=0.72,
        )
        assert baseline_eval is not None
        assert baseline_eval.baseline_metrics.trades_count == 4
        # Proposed regime_weights disable TRENDING_DOWN (0.0), skipping the 2 OOS losing trades.
        assert baseline_eval.proposed_metrics.trades_count == 2
        assert baseline_eval.proposed_metrics.net_pnl > baseline_eval.baseline_metrics.net_pnl
        assert baseline_eval.demonstrates_improvement is True

    def test_oos_evaluation_applies_baseline_and_pruned_allowed_regimes(self):
        base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        in_sample = [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120") if idx < 5 else Decimal("80"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + idx * 60,
                entry_regime=(
                    MarketRegime.TRENDING_UP.value if idx < 5 else MarketRegime.TRENDING_DOWN.value
                ),
            )
            for idx in range(10)
        ]
        # OOS has 1 TRENDING_UP win, 1 TRENDING_DOWN loss, and 1 ILLIQUID trade (excluded by baseline allow-list).
        oos_trades = [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1000,
                entry_regime=MarketRegime.TRENDING_UP.value,
            ),
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("80"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1060,
                entry_regime=MarketRegime.TRENDING_DOWN.value,
            ),
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("70"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1120,
                entry_regime=MarketRegime.ILLIQUID.value,
            ),
        ]

        cfg = {
            "strategies": [
                {
                    "name": "StratA",
                    "weight": 1.0,
                    "allowed_regimes": [
                        MarketRegime.TRENDING_UP.value,
                        MarketRegime.TRENDING_DOWN.value,
                    ],
                }
            ]
        }
        _, _, baseline_eval = StrategyOptimizer.evaluate_candidate_diagnostics(
            current_asset_config=cfg,
            trades=in_sample + oos_trades,
            timezone_str="UTC",
            train_ratio=0.77,
        )
        assert baseline_eval is not None
        # Baseline allow-list excludes ILLIQUID (2 OOS trades); proposed prunes TRENDING_DOWN too (1 OOS trade).
        assert baseline_eval.baseline_metrics.trades_count == 2
        assert baseline_eval.proposed_metrics.trades_count == 1
        assert baseline_eval.proposed_metrics.net_pnl > baseline_eval.baseline_metrics.net_pnl

    def test_zero_base_weight_stays_inactive_even_with_positive_regime_override(self):
        base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        trade = _make_trade(
            entry_price=Decimal("100"),
            exit_price=Decimal("120"),
            winning_strategy="StratA",
            entry_strategy_attributions={"StratA": 1.0},
            entry_timestamp=base_ts,
            entry_regime=MarketRegime.TRENDING_UP.value,
        )
        regime_settings = StrategyOptimizer._extract_regime_settings(  # pylint: disable=protected-access
            [
                {
                    "name": "StratA",
                    "weight": 0.0,
                    "regime_weights": {MarketRegime.TRENDING_UP.value: 2.0},
                }
            ]
        )
        weighted = StrategyOptimizer._calculate_trade_weighted_net(  # pylint: disable=protected-access
            trade=trade,
            weights={"StratA": 0.0},
            avg_w=1.0,
            regime_settings=regime_settings,
        )
        assert weighted is None

    def test_normalizes_existing_lowercase_regime_weights_before_merging(self):
        base_ts = 1781085600.0
        trades = _make_regime_trades(
            "StratA",
            MarketRegime.TRENDING_DOWN.value,
            wins=0,
            losses=5,
            start_ts=base_ts,
        )
        strategies = [
            {
                "name": "StratA",
                "weight": 1.0,
                "regime_weights": {"trending_down": 1.0, "extreme": 0.25},
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        assert len(changes) == 1
        new_weights = changes[0].new_value
        assert new_weights == {
            MarketRegime.TRENDING_DOWN.value: 0.0,
            MarketRegime.EXTREME.value: 0.25,
        }
        validated = StrategyConfig(
            name="StratA",
            type=StrategyType.STATIC,
            class_name="StratA",
            weight=1.0,
            regime_weights=new_weights,
        )
        assert validated.regime_weights == {
            MarketRegime.TRENDING_DOWN: 0.0,
            MarketRegime.EXTREME: 0.25,
        }

        unchanged = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=[
                {
                    "name": "StratA",
                    "weight": 1.0,
                    "regime_weights": {"trending_down": 0.0, "extreme": 0.25},
                }
            ],
            trades=trades,
            min_trades_per_regime=5,
        )
        assert not unchanged

    def test_normalizes_case_insensitive_allowed_regimes_before_pruning(self):
        base_ts = 1781085600.0
        trades = _make_regime_trades(
            "StratA",
            MarketRegime.TRENDING_DOWN.value,
            wins=0,
            losses=5,
            start_ts=base_ts,
        )
        strategies = [
            {
                "name": "StratA",
                "weight": 1.0,
                "allowed_regimes": ["trending_up", "trending_down"],
            }
        ]

        changes = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=strategies,
            trades=trades,
            min_trades_per_regime=5,
        )
        allowed_change = next(
            c
            for c in changes
            if c.path == "assets.BTC_USD.strategies.StratA.allowed_regimes"
        )
        assert allowed_change.new_value == [MarketRegime.TRENDING_UP.value]

        no_allowed_change = StrategyOptimizer._build_regime_changes(  # pylint: disable=protected-access
            ticker_symbol="BTC_USD",
            strategies_config=[
                {
                    "name": "StratA",
                    "weight": 1.0,
                    "allowed_regimes": ["trending_up", "TRENDING_UP"],
                }
            ],
            trades=trades,
            min_trades_per_regime=5,
        )
        assert not any(
            c.path == "assets.BTC_USD.strategies.StratA.allowed_regimes"
            for c in no_allowed_change
        )

    def test_oos_evaluation_uses_exit_regime_fallback_when_entry_regime_missing(self):
        base_ts = datetime(2026, 6, 10, 10, 0, 0, tzinfo=timezone.utc).timestamp()
        in_sample = [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120") if idx < 5 else Decimal("80"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + idx * 60,
                entry_regime=MarketRegime.TRENDING_UP.value if idx < 5 else None,
                exit_regime=None if idx < 5 else MarketRegime.TRENDING_DOWN.value,
            )
            for idx in range(10)
        ]
        oos_trades = [
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("120"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1000,
                entry_regime=MarketRegime.TRENDING_UP.value,
            ),
            _make_trade(
                entry_price=Decimal("100"),
                exit_price=Decimal("80"),
                winning_strategy="StratA",
                entry_strategy_attributions={"StratA": 1.0},
                entry_timestamp=base_ts + 1060,
                entry_regime=None,
                exit_regime=MarketRegime.TRENDING_DOWN.value,
            ),
        ]

        cfg = {"strategies": [{"name": "StratA", "weight": 1.0, "allowed_regimes": None}]}
        _, _, baseline_eval = StrategyOptimizer.evaluate_candidate_diagnostics(
            current_asset_config=cfg,
            trades=in_sample + oos_trades,
            timezone_str="UTC",
            train_ratio=0.84,
        )
        assert baseline_eval is not None
        assert baseline_eval.baseline_metrics.trades_count == 2
        assert baseline_eval.proposed_metrics.trades_count == 1
        assert baseline_eval.proposed_metrics.net_pnl > baseline_eval.baseline_metrics.net_pnl
