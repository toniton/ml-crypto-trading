import pytest
import yaml

from src.agent import ConfigChange, ConfigurationProposal
from src.agent.configuration.configuration_service import ConfigurationService
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import VcsError
from tests.unit.agent.conftest import SAMPLE_CONFIG
from tests.unit.api_server.helpers import make_temp_db_manager


class TestConfigurationService:
    def test_loads_yaml(self, vcs):
        service = ConfigurationService(vcs)
        raw = service.load_raw_config()
        assert raw["assets"][0]["consensus"]["buy"] == 1.3
        assert raw["assets"][0]["base_ticker_symbol"] == "BTC"

    def test_valid_proposal(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="Take more trades.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy", old_value=1.3, new_value=1.1,
                    reason="Lower buy threshold allows more signals.",
                )
            ],
            risks=["Lower-quality signals."],
            expected_effect="More buy signals.",
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is True
        assert validation.errors == []

    def test_rejects_unknown_path(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="bad",
            changes=[ConfigChange(path="does.not.exist", old_value=None, new_value=1, reason="nope")],
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert any("Unknown configuration path" in error for error in validation.errors)

    def test_rejects_llm_path_as_unknown(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="leak",
            changes=[ConfigChange(path="llm.api_key", old_value="super-secret", new_value="hacked", reason="x")],
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert any("Unknown configuration path" in error for error in validation.errors)

    def test_rejects_constraint_violation(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="too aggressive",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3, new_value=15.0, reason="max aggressiveness",
                ),
            ],
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert any("violates constraint" in error for error in validation.errors)

    def test_rejects_type_mismatch(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="wrong type",
            changes=[ConfigChange(path="assets.BTC_USD.consensus.buy", old_value=1.3, new_value="high", reason="x")],
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is False

    def test_apply_proposal_returns_patched_copy(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="update schedule",
            changes=[
                ConfigChange(path="assets.BTC_USD.schedule", old_value=1, new_value=2, reason="hourly cadence"),
            ],
        )
        updated, warnings = service.apply_proposal(proposal)
        assert updated["assets"][0]["schedule"] == 2
        assert not warnings

    def test_apply_proposal_warns_on_stale_old_value(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="stale",
            changes=[
                ConfigChange(path="assets.BTC_USD.consensus.buy", old_value=0.9, new_value=1.5, reason="x"),
            ],
        )
        _, warnings = service.apply_proposal(proposal)
        assert len(warnings) == 1
        assert "rebased" in warnings[0]

    def test_render_diff(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="less conservative",
            changes=[
                ConfigChange(path="assets.BTC_USD.consensus.buy", old_value=1.3, new_value=1.05, reason="more trades")
            ],
            risks=["Noise"],
            expected_effect="more signals",
        )
        rendered = service.render_proposed_diff(proposal)
        assert "assets.BTC_USD.consensus.buy: 1.3 -> 1.05" in rendered
        assert "Noise" in rendered

    def test_render_diff_with_warnings(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="aggro",
            changes=[ConfigChange(path="dynamic_quantity", old_value="a", new_value="b", reason="r")],
        )
        rendered = service.render_proposed_diff(proposal, warnings=["global setting applies to all assets"])
        assert "Warnings:" in rendered
        assert "global setting applies to all assets" in rendered

    def test_render_catalog(self, vcs):
        service = ConfigurationService(vcs)
        rendered = service.render_catalog()
        assert "assets.BTC_USD.guard_config.max_drawdown_percentage" in rendered

    def test_build_configuration_view_groups_fields_and_strategies(self, vcs):
        service = ConfigurationService(vcs)
        view = service.build_configuration_view("BTC_USD")
        assert view.asset == "BTC_USD"
        assert view.base == "BTC" and view.quote == "USD"
        assert view.name == "Bitcoin (Crypto.com)"
        assert view.field_count > 0
        assert view.editable_count > 0

        section_titles = [section.title for section in view.sections]
        assert "Asset identity" in section_titles
        assert "Consensus thresholds" in section_titles
        assert "Drawdown guard" in section_titles

        consensus = next(section for section in view.sections if section.title == "Consensus thresholds")
        consensus_paths = [field.path for field in consensus.fields]
        assert "assets.BTC_USD.consensus.buy" in consensus_paths
        assert "assets.BTC_USD.consensus.sell" in consensus_paths

        buy_row = next(field for field in consensus.fields if field.name == "buy")
        assert buy_row.type == "decimal"
        assert buy_row.mutable is True
        assert buy_row.value == 1.3
        assert buy_row.enum_values == []

        stat_labels = [card.label for card in view.stats]
        assert "Exchange" in stat_labels
        assert "Buy ≥" in stat_labels
        assert "Strategies" in stat_labels
        assert "Cadence" not in stat_labels
        buy_stat = next(card for card in view.stats if card.label == "Buy ≥")
        assert buy_stat.tint == "buy"

        visible_paths = [field.path for section in view.sections for field in section.fields]
        assert "assets.BTC_USD.quote_decimals" not in visible_paths
        assert "assets.BTC_USD.quantity_decimals" not in visible_paths

        # The edit catalog remains untouched — hidden fields are still addressable by proposals.
        catalog_paths = {field.path for field in service.get_field_catalog()}
        assert "assets.BTC_USD.quote_decimals" in catalog_paths
        assert "assets.BTC_USD.quantity_decimals" in catalog_paths

        assert view.signal_window is not None
        # pydantic v2: astroid resolves model fields to FieldInfo at class level.
        assert view.signal_window.min == 0.05 and view.signal_window.max == 10.0  # pylint: disable=no-member
        assert view.signal_window.buy == 1.3 and view.signal_window.sell == 0.5  # pylint: disable=no-member

    def test_build_configuration_view_includes_strategies(self):
        with open("examples/configurations/trading-config.yaml", encoding="utf-8") as stream:
            content = yaml.safe_load(stream)

        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(content, author="test", message="seed")

        service = ConfigurationService(vcs)
        view = service.build_configuration_view("BTC_USD")

        strategy_names = [card.name for card in view.strategies]
        assert "RsiOversoldBuy" in strategy_names
        assert "RsiOverboughtSell" in strategy_names
        breakout = next(card for card in view.strategies if card.name == "BreakoutBuy")
        assert breakout.action == "BUY"
        assert breakout.kind == "DYNAMIC"
        assert breakout.expression == "close > sma(50) and range_pct > 0.03"
        hammer = next(card for card in view.strategies if card.name == "HammerAccumulationStrategy")
        assert hammer.kind == "STATIC"
        assert hammer.class_name == "HammerAccumulationStrategy"

    def test_proposal_without_changes_invalid(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(summary="nothing", changes=[])
        assert service.validate_proposal(proposal).valid is False


class TestValueNormalization:
    def test_string_number_is_coerced_before_being_written(self, vcs):
        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="less conservative",
            changes=[
                ConfigChange(path="assets.BTC_USD.consensus.buy", old_value=1.3, new_value="1.1", reason="r"),
            ],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is True
        assert proposal.changes[0].new_value == 1.1
        assert isinstance(proposal.changes[0].new_value, float)

        patched, _ = service.apply_proposal(proposal)
        assert patched["assets"][0]["consensus"]["buy"] == 1.1
        assert isinstance(patched["assets"][0]["consensus"]["buy"], float)


class TestPreExistingConfigErrors:
    @staticmethod
    def _vcs_with_stale_value():
        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        raw = yaml.safe_load(SAMPLE_CONFIG)
        raw["assets"][0]["guard_config"]["max_drawdown_percentage"] = 5.0
        vcs.commit(raw, author="test", message="stale seed")
        return vcs

    def test_unrelated_stale_value_does_not_reject_the_proposal(self):
        service = ConfigurationService(self._vcs_with_stale_value())
        proposal = ConfigurationProposal(
            summary="less conservative",
            changes=[
                ConfigChange(path="assets.BTC_USD.consensus.buy", old_value=1.3, new_value=1.1, reason="r"),
            ],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is True
        assert any("already invalid" in warning for warning in validation.warnings)

    def test_stale_value_is_still_enforced_when_the_proposal_touches_it(self):
        service = ConfigurationService(self._vcs_with_stale_value())
        proposal = ConfigurationProposal(
            summary="worse",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.guard_config.max_drawdown_percentage",
                    old_value=5.0, new_value=9.0, reason="r",
                ),
            ],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert any("violates constraint" in error for error in validation.errors)


class TestErrorMessages:
    CONFIG_WITH_STRATEGY = """
assets:
  - name: "Bitcoin (Crypto.com)"
    base_ticker_symbol: "BTC"
    quote_ticker_symbol: "USD"
    exchange: "CRYPTO_DOT_COM"
    min_quantity: 0.00005
    quote_decimals: 2
    quantity_decimals: 5
    candles_timeframe: "MIN1"
    schedule: 1
    consensus:
      buy: 1.3
      sell: 0.5
    strategies:
      - name: "Trend"
        type: "DYNAMIC"
        action: "BUY"
        expression: "close > 100"
        enabled: true
dynamic_quantity: "max(min_qty, eq * 0.1)"
"""

    def test_model_level_error_reports_the_changed_leaf(self):
        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(yaml.safe_load(self.CONFIG_WITH_STRATEGY), author="test", message="seed")

        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="switch strategy type",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.Trend.type",
                    old_value="DYNAMIC", new_value="STATIC", reason="r",
                ),
            ],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert any("value 'STATIC'" in error for error in validation.errors)
        assert not any("{" in error for error in validation.errors)

    def test_empty_expression_is_rejected(self):
        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(yaml.safe_load(self.CONFIG_WITH_STRATEGY), author="test", message="seed")

        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="blank the expression",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.Trend.expression",
                    old_value="close > 100", new_value="", reason="r",
                ),
            ],
        )

        assert service.validate_proposal(proposal).valid is False

    def test_get_asset_config_snapshot_returns_config_and_commit_hash(self, vcs):
        service = ConfigurationService(vcs)
        head_commit = vcs.resolve_commit_hash("HEAD")
        asset_config, commit_hash = service.get_asset_config_snapshot("BTC_USD")

        assert commit_hash == head_commit
        assert asset_config is not None
        assert asset_config["base_ticker_symbol"] == "BTC"
        assert asset_config["quote_ticker_symbol"] == "USD"

    def test_apply_proposal_to_vcs_succeeds_when_base_commit_matches(self, vcs):
        service = ConfigurationService(vcs)
        head_commit = vcs.resolve_commit_hash("HEAD")
        proposal = ConfigurationProposal(
            summary="Adjust buy threshold.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.1,
                    reason="more signals",
                )
            ],
            base_commit_hash=head_commit,
        )

        commit, warnings = service.apply_proposal_to_vcs(proposal)
        assert commit.hash
        assert vcs.resolve_commit_hash("HEAD") == commit.hash
        assert not warnings

    def test_apply_proposal_to_vcs_accepts_short_base_commit_prefix(self, vcs):
        service = ConfigurationService(vcs)
        head_commit = vcs.resolve_commit_hash("HEAD")
        proposal = ConfigurationProposal(
            summary="Adjust buy threshold with short hash.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.1,
                    reason="more signals",
                )
            ],
            base_commit_hash=head_commit[:8],
        )

        commit, _ = service.apply_proposal_to_vcs(proposal)
        assert vcs.resolve_commit_hash("HEAD") == commit.hash

    def test_apply_proposal_to_vcs_raises_vcs_error_on_commit_divergence(self, vcs):
        service = ConfigurationService(vcs)
        stale_commit = "stale-commit-hash-000000000000"
        proposal = ConfigurationProposal(
            summary="Stale proposal.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.1,
                    reason="more signals",
                )
            ],
            base_commit_hash=stale_commit,
        )

        with pytest.raises(VcsError, match="Configuration has diverged from base commit"):
            service.apply_proposal_to_vcs(proposal)

    def test_apply_proposal_to_vcs_raises_value_error_on_expired_proposal(self, vcs):
        service = ConfigurationService(vcs)
        head_commit = vcs.resolve_commit_hash("HEAD")
        proposal = ConfigurationProposal(
            summary="Expired proposal.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.1,
                    reason="more signals",
                )
            ],
            base_commit_hash=head_commit,
            created_at=1000.0,
            ttl_seconds=3600,
        )

        with pytest.raises(ValueError, match="has expired"):
            service.apply_proposal_to_vcs(proposal)

    def test_render_catalog_documents_consensus_odds_ratio(self, vcs):
        service = ConfigurationService(vcs)
        rendered = service.render_catalog()
        assert "factor / (1 + factor)" in rendered
        assert "NOT a raw weight sum" in rendered

    def test_validate_proposal_node_warns_on_high_consensus_factor(self, vcs):
        from src.agent.configuration.nodes.validate_proposal import \
            ValidateProposalNode

        service = ConfigurationService(vcs)
        node = ValidateProposalNode(service)

        high_proposal = ConfigurationProposal(
            summary="Tighten buy threshold.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=4.5,
                    reason="tighten",
                )
            ],
        )
        high_result = node({"proposal": high_proposal})["validation"]
        assert high_result.valid is True
        assert any("81.8%" in w and "factor / (1 + factor)" in w for w in high_result.warnings)

        normal_proposal = ConfigurationProposal(
            summary="Moderate buy threshold.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.5,
                    reason="moderate",
                )
            ],
        )
        normal_result = node({"proposal": normal_proposal})["validation"]
        assert normal_result.valid is True
        assert not any("weighted odds ratio" in w for w in normal_result.warnings)

    def test_null_target_asset_string_does_not_emit_global_scoping_warning(self, vcs):
        from src.agent.configuration.nodes.validate_proposal import \
            ValidateProposalNode
        from src.agent.router.models import AgentGoal, AgentReferences

        goal = AgentGoal(objective="Lower BTC_USD consensus.buy to 1.0", target_asset="null")
        assert goal.target_asset is None
        refs = AgentReferences(asset="None")
        assert refs.asset is None

        service = ConfigurationService(vcs)
        node = ValidateProposalNode(service)
        proposal = ConfigurationProposal(
            summary="Adjust BTC_USD consensus buy threshold to 1.0.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.0,
                    reason="50% weighted quorum",
                )
            ],
        )

        class _FakeRequest:
            def __init__(self, g: AgentGoal):
                self.goal = g

        result = node({"proposal": proposal, "request": _FakeRequest(goal)})["validation"]
        assert result.valid is True
        assert result.warnings == []

        other_asset_goal = AgentGoal(objective="Adjust DOGE", target_asset="DOGE_USD")
        cross_asset = node({"proposal": proposal, "request": _FakeRequest(other_asset_goal)})["validation"]
        assert any("targets a different asset" in w for w in cross_asset.warnings)
        assert not any("is a global setting" in w for w in cross_asset.warnings)

    def test_render_catalog_surfaces_inherited_dynamic_strategy_expressions(self):
        with open("examples/configurations/trading-config.yaml", encoding="utf-8") as stream:
            content = yaml.safe_load(stream)
        for strategy in content["assets"][0]["strategies"]:
            if strategy["name"] in {"RsiOversoldBuy", "RsiOverboughtSell"}:
                strategy["expression"] = None

        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(content, author="test", message="seed")

        service = ConfigurationService(vcs)
        catalog = service.get_field_catalog()
        rsi_buy_expr = next(
            field for field in catalog if field.path == "assets.BTC_USD.strategies.RsiOversoldBuy.expression"
        )
        assert rsi_buy_expr.value is None
        assert rsi_buy_expr.inherited_note == "inherited from strategies.yaml: 'rsi(14) < 25'"

        rendered = service.render_catalog()
        assert (
            "assets.BTC_USD.strategies.RsiOversoldBuy.expression [editable, string] = None "
            "(inherited from strategies.yaml: 'rsi(14) < 25')"
        ) in rendered
        assert (
            "assets.BTC_USD.strategies.RsiOverboughtSell.expression [editable, string] = None "
            "(inherited from strategies.yaml: 'rsi(14) > 78 and position_qty > 0')"
        ) in rendered

    def test_stringified_old_values_do_not_trigger_false_rebase_warnings(self):
        with open("examples/configurations/trading-config.yaml", encoding="utf-8") as stream:
            content = yaml.safe_load(stream)
        for strategy in content["assets"][0]["strategies"]:
            if strategy["name"] == "RsiOversoldBuy":
                strategy["expression"] = None

        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(content, author="test", message="seed")

        service = ConfigurationService(vcs)
        proposal = ConfigurationProposal(
            summary="Update RSI expression and buy threshold.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy.expression",
                    old_value="null",
                    new_value="rsi(14) < 28",
                    reason="slightly looser oversold",
                ),
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value="1.3",
                    new_value=2.1,
                    reason="require unanimous buy",
                ),
            ],
        )
        validation = service.validate_proposal(proposal)
        assert validation.valid is True
        assert not any("rebased" in warning for warning in validation.warnings)
        assert proposal.changes[0].old_value is None
        assert proposal.changes[1].old_value == 1.3

        _, apply_warnings = service.apply_proposal(proposal)
        assert not any("rebased" in warning for warning in apply_warnings)

    def test_consensus_noop_warning_flags_discrete_noops_and_allows_boundary_crossings(self):
        with open("examples/configurations/trading-config.yaml", encoding="utf-8") as stream:
            content = yaml.safe_load(stream)

        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(content, author="test", message="seed")

        service = ConfigurationService(vcs)
        noop_proposal = ConfigurationProposal(
            summary="Small consensus tweaks.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=1.5,
                    reason="minor buy tweak",
                ),
                ConfigChange(
                    path="assets.BTC_USD.consensus.sell",
                    old_value=0.5,
                    new_value=0.6,
                    reason="minor sell tweak",
                ),
            ],
        )
        noop_result = service.validate_proposal(noop_proposal)
        assert noop_result.valid is True
        assert any("assets.BTC_USD.consensus.buy" in w and "no-op" in w for w in noop_result.warnings)
        assert any("assets.BTC_USD.consensus.sell" in w and "no-op" in w for w in noop_result.warnings)

        boundary_proposal = ConfigurationProposal(
            summary="Cross buy quorum boundary.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=1.3,
                    new_value=2.1,
                    reason="require 3 of 3 BUY votes",
                ),
            ],
        )
        boundary_result = service.validate_proposal(boundary_proposal)
        assert boundary_result.valid is True
        assert not any("no-op" in w for w in boundary_result.warnings)

    def test_sell_expression_semantic_warnings_flag_missing_guard_and_whipsaw_overlap(self):
        with open("examples/configurations/trading-config.yaml", encoding="utf-8") as stream:
            content = yaml.safe_load(stream)

        db_mgr = make_temp_db_manager()
        vcs = VCSService(db_mgr)
        vcs.commit(content, author="test", message="seed")

        service = ConfigurationService(vcs)
        bad_sell = ConfigurationProposal(
            summary="Broad sell expression.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOverboughtSell.expression",
                    old_value=None,
                    new_value="rsi(14) >= 70 or close >= sma(20)",
                    reason="broad sell",
                ),
            ],
        )
        bad_result = service.validate_proposal(bad_sell)
        assert bad_result.valid is True
        assert any("position_qty" in w for w in bad_result.warnings)
        assert any("whipsaw" in w and "BreakoutBuy" in w for w in bad_result.warnings)

        clean_sell = ConfigurationProposal(
            summary="Guarded sell expression.",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOverboughtSell.expression",
                    old_value=None,
                    new_value="rsi(14) >= 75 and position_qty > 0",
                    reason="tighter overbought exit",
                ),
            ],
        )
        clean_result = service.validate_proposal(clean_sell)
        assert clean_result.valid is True
        assert not any("position_qty" in w or "whipsaw" in w for w in clean_result.warnings)

    def test_generate_proposal_node_omits_hardcoded_eth_diagnostic_context(self, vcs):
        from src.agent.configuration.nodes.generate_proposal import \
            GenerateProposalNode
        from src.agent.router.models import AgentGoal

        captured_prompts: list[str] = []

        class _FakeTool:
            def invoke(self, params: dict) -> str:
                return f"config for {params['ticker_symbol']}"

        class _FakeLlm:
            def get_tool(self, name: str):
                return _FakeTool() if name == "get_configuration" else None

            def generate_structured(self, schema, prompt: str, system_prompt: str):
                captured_prompts.append(prompt)
                return ConfigurationProposal(
                    summary="No changes.",
                    changes=[],
                )

        class _FakeRequest:
            def __init__(self, target_asset: str | None):
                self.goal = AgentGoal(objective="Review config", target_asset=target_asset)

        node = GenerateProposalNode(_FakeLlm(), ConfigurationService(vcs))
        node({"request": _FakeRequest("CRO_USD"), "catalog_context": "catalog"})
        assert len(captured_prompts) == 1
        assert "RETRIEVED ASSET CONFIGURATION (CRO_USD)" in captured_prompts[0]
        assert "MIN_NOTIONAL" not in captured_prompts[0]
        assert "ETH_USD" not in captured_prompts[0]

        node({"request": _FakeRequest(None), "catalog_context": "catalog"})
        assert len(captured_prompts) == 2
        assert "RETRIEVED ASSET CONFIGURATION" not in captured_prompts[1]
        assert "ETH_USD" not in captured_prompts[1]
