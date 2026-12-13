from __future__ import annotations

import copy
import time
from typing import Any, List, Optional, Tuple

from pydantic import ValidationError

from src.agent.configuration.models import (ApprovalBlock, ConfigChange,
                                            ConfigurationDiffBlock,
                                            ConfigurationPresentation,
                                            ConfigurationProposal,
                                            ConfigurationViewBlock, FieldRow,
                                            MarkdownBlock, SectionCard,
                                            SignalWindow, StatCard,
                                            StrategyCard, UIBlock,
                                            ValidationResult)
from src.agent.configuration.schema import (TRADING_CONFIG_ADAPTER,
                                            ConfigField, ConfigurationSchema)
from src.configuration.trading_config import TradingConfig
from src.logging.agent_logging_mixin import AgentLoggingMixin
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import VcsError


from api.interfaces.trade_action import TradeAction
from src.configuration.strategies_config import StrategiesConfig
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.strategies.strategy_resolver import StrategyResolver

class ConfigurationService(AgentLoggingMixin):
    def __init__(
            self,
            vcs: VCSService,
            strategy_registry: Optional[StrategyRegistry] = None,
    ):
        self._vcs = vcs
        self._strategy_registry = strategy_registry
        self._schema = ConfigurationSchema(strategy_registry=strategy_registry)

    def get_strategy_registry(self) -> StrategyRegistry:
        if self._strategy_registry is None:
            try:
                self._strategy_registry = StrategyRegistry(StrategiesConfig().strategies)
            except Exception as exc:  # pylint: disable=broad-except
                self.agent_logger.warning(f"Failed to load predefined strategies registry: {exc}")
                self._strategy_registry = StrategyRegistry([])
        return self._strategy_registry

    @property
    def vcs(self) -> VCSService:
        return self._vcs

    def get_head_commit_hash(self) -> Optional[str]:
        if self._vcs is None:
            return None
        try:
            return self._vcs.resolve_commit_hash("HEAD")
        except VcsError:
            return None

    def get_asset_config_snapshot(
            self, ticker_symbol: str, ref: str = "HEAD"
    ) -> Tuple[Optional[dict], Optional[str]]:
        if self._vcs is None:
            return None, None
        try:
            commit_hash = self._vcs.resolve_commit_hash(ref)
            raw = self._vcs.checkout(commit_hash)
        except VcsError:
            return None, None

        target = ticker_symbol.strip()
        for entry in raw.get("assets", []) or []:
            sym = f"{entry.get('base_ticker_symbol')}_{entry.get('quote_ticker_symbol')}"
            if sym == target:
                return entry, commit_hash
        return None, commit_hash

    def get_asset_config(self, ticker_symbol: str) -> Optional[dict]:
        config, _ = self.get_asset_config_snapshot(ticker_symbol)
        return config

    def load_raw_config(self) -> dict:
        try:
            return self._vcs.checkout("HEAD")
        except VcsError:
            self.agent_logger.warning("No committed configuration at HEAD.")
            return {}

    def get_field_catalog(self) -> List[ConfigField]:
        return self._schema.build_field_catalog(self.load_raw_config())

    def render_catalog(self) -> str:
        return self._schema.render_catalog(self.get_field_catalog())

    def render_configuration_view(self, target_asset: Optional[str] = None) -> str:
        fields = self.get_field_catalog()
        if target_asset:
            prefix = f"assets.{target_asset}."
            fields = [field for field in fields if field.path.startswith(prefix)]
        return self._schema.render_catalog(fields)

    @staticmethod
    def _parse_enum_values(field: ConfigField) -> list[str]:
        for constraint in field.constraints:
            if constraint.startswith("value in {"):
                inner = constraint[len("value in {"): -1]
                return [item.strip() for item in inner.split(",") if item.strip()]
        return []

    @staticmethod
    def _section_for_field(field: ConfigField) -> str:
        """Returns a section key for a field based on its catalog path."""
        path = field.path
        if ".consensus." in path or path.endswith(".consensus"):
            return "consensus"
        if ".guard_config." in path or path.endswith(".guard_config"):
            return "drawdown_guard"
        if ".strategies." in path or path.endswith(".strategies"):
            return "strategies"
        if path.startswith("health."):
            return "health"
        if ".portfolio.exposure." in path:
            return "portfolio_exposure"
        if ".portfolio.regime." in path:
            return "market_regime"
        if ".portfolio.guard." in path:
            return "portfolio_guard"
        if path.endswith(".base_ticker_symbol") or path.endswith(".quote_ticker_symbol"):
            return "identity"
        if path.endswith(".separator") or path.endswith(".exchange"):
            return "identity"
        if path.endswith(".quantity_decimals") or path.endswith(".quote_decimals"):
            return "identity"
        if path.endswith(".name") or path.endswith(".enabled"):
            return "identity"
        if path.endswith(".candles_timeframe") or path.endswith(".schedule"):
            return "market_feed"
        if path.endswith(".min_quantity") or path.endswith(".dynamic_quantity"):
            return "trade_sizing"
        return "other"

    _SECTION_DEFINITIONS: dict[str, tuple[str, str, str]] = {
        "identity": ("Asset identity",
                     "Fixed pair metadata. Locked at the exchange level — these values cannot be changed at runtime.",
                     "assets.{asset}"),
        "market_feed": ("Market feed", "How often candles stream in and how frequently the strategy loop ticks.",
                        "assets.{asset}"),
        "consensus": (
            "Consensus thresholds",
            "Weighted odds ratio required for quorum: vote share >= factor / (1 + factor) "
            "(e.g. 1.0 = 50%). Strategies vote; consensus decides.",
            "assets.{asset}.consensus",
        ),
        "drawdown_guard": ("Drawdown guard",
                           "Circuit breaker. Halts trading when losses breach the tolerated drawdown window.",
                           "assets.{asset}.guard_config"),
        "trade_sizing": ("Trade sizing", "Minimum executable order size on the exchange.", "assets.{asset}"),
        "portfolio_exposure": ("Portfolio exposure overrides",
                               "Asset-level exposure caps overriding global portfolio limits.",
                               "assets.{asset}.portfolio.exposure"),
        "market_regime": ("Market regime overrides",
                          "Asset-level volatility, trend, and spread thresholds for regime detection.",
                          "assets.{asset}.portfolio.regime"),
        "portfolio_guard": ("Portfolio guard overrides",
                            "Asset-level portfolio drawdown, daily loss, and reserve guardrails.",
                            "assets.{asset}.portfolio.guard"),
        "health": ("Health monitoring",
                   "Global health state machine thresholds and automatic recovery hysteresis.",
                   "health"),
    }

    _SCHEDULE_LABELS: dict = {0: "second", 1: "minute", 2: "hour", 3: "day", 4: "week", 5: "month"}

    _HIDDEN_VIEW_FIELD_NAMES: frozenset[str] = frozenset({"quote_decimals", "quantity_decimals"})

    def build_configuration_view(self, target_asset: str) -> ConfigurationViewBlock:
        fields = self.get_field_catalog()
        prefix = f"assets.{target_asset}."
        asset_fields = [
            field for field in fields
            if (field.path.startswith(prefix) or field.path.startswith("health."))
            and self._is_visible_in_view(field)
        ]

        non_strategy_sections = [
            self._section_for_field(field) for field in asset_fields
            if self._section_for_field(field) != "strategies"
        ]
        field_rows = [
            self._to_field_row(field)
            for field in asset_fields
            if self._section_for_field(field) != "strategies"
        ]

        by_section: dict[str, list[FieldRow]] = {}
        for section_key, row in zip(non_strategy_sections, field_rows):
            by_section.setdefault(section_key, []).append(row)

        sections: list[SectionCard] = []
        for key, (title, description, path_template) in self._SECTION_DEFINITIONS.items():
            rows = by_section.get(key)
            if not rows:
                continue
            rows.sort(key=lambda row: row.path)
            sections.append(
                SectionCard(
                    title=title,
                    path=path_template.format(asset=target_asset),
                    description=description,
                    fields=rows,
                )
            )

        strategies = self._build_strategy_cards(asset_fields, target_asset)

        raw_config = self.load_raw_config()
        asset_entry = ConfigurationSchema.find_asset_entry(raw_config, target_asset)
        return self._assemble_view(asset_entry, sections, strategies, field_rows, target_asset)

    @staticmethod
    def _is_visible_in_view(field: ConfigField) -> bool:
        return field.path.rsplit(".", 1)[-1] not in ConfigurationService._HIDDEN_VIEW_FIELD_NAMES

    def _to_field_row(self, field: ConfigField) -> FieldRow:
        return FieldRow(
            name=field.path.rsplit(".", 1)[-1],
            path=field.path,
            value=field.value,
            type=field.type,
            mutable=field.mutable,
            description=field.description,
            constraints=list(field.constraints),
            enum_values=self._parse_enum_values(field),
        )

    def _build_strategy_cards(self, asset_fields: list[ConfigField], asset_symbol: str) -> list[StrategyCard]:
        grouping: dict[str, dict[str, ConfigField]] = {}
        for field in asset_fields:
            if self._section_for_field(field) != "strategies":
                continue
            parts = field.path.split(".")
            if len(parts) < 5:
                continue
            strategy_name = parts[3]
            field_name = ".".join(parts[4:])
            grouping.setdefault(strategy_name, {})[field_name] = field

        cards: list[StrategyCard] = []
        for name, components in grouping.items():
            def value(field_name: str) -> Optional[Any]:
                field = components.get(field_name)
                return field.value if field is not None else None

            raw_weight = value("weight")
            raw_allowed = value("allowed_regimes")
            raw_regime_weights = value("regime_weights")
            coerced_weight = self._coerce_weight(raw_weight)
            coerced_regime_weights: Optional[dict[str, float]] = None
            if isinstance(raw_regime_weights, dict):
                coerced_regime_weights = {}
                for key, val in raw_regime_weights.items():
                    coerced_val = self._coerce_weight(val)
                    if coerced_val is not None:
                        coerced_regime_weights[str(key).strip().upper()] = coerced_val
            cards.append(
                StrategyCard(
                    name=name,
                    path=f"assets.{asset_symbol}.strategies.{name}",
                    action=str(value("action")) if value("action") is not None else "",
                    kind=str(value("type")) if value("type") is not None else "",
                    enabled=value("enabled") if value("enabled") is not None else None,
                    weight=coerced_weight,
                    expression=value("expression") if value("expression") is not None else None,
                    class_name=value("class_name") if value("class_name") is not None else None,
                    schedule_timezone=value("schedule.timezone"),
                    schedule_windows=value("schedule.windows"),
                    allowed_regimes=[str(r) for r in raw_allowed] if isinstance(raw_allowed, list) else None,
                    regime_weights=coerced_regime_weights,
                )
            )
        return sorted(cards, key=lambda card: card.name)

    def _assemble_view(
            self,
            asset_entry: Optional[dict],
            sections: list[SectionCard],
            strategies: list[StrategyCard],
            field_rows: list[FieldRow],
            asset_symbol: str,
    ) -> ConfigurationViewBlock:
        stats = self._build_stat_cards(asset_entry)
        signal_window = self._build_signal_window(asset_entry)
        editable_count = sum(1 for row in field_rows if row.mutable)
        return ConfigurationViewBlock(
            asset=asset_symbol,
            name=asset_entry.get("name", asset_symbol) if asset_entry else asset_symbol,
            base=asset_entry.get("base_ticker_symbol", "") if asset_entry else "",
            quote=asset_entry.get("quote_ticker_symbol", "") if asset_entry else "",
            stats=stats,
            sections=sections,
            strategies=strategies,
            signal_window=signal_window,
            editable_count=editable_count,
            field_count=len(field_rows),
        )

    def _build_stat_cards(self, asset_entry: Optional[dict]) -> list[StatCard]:
        if not asset_entry:
            return []
        consensus = asset_entry.get("consensus") or {}
        cards = [
            StatCard(label="Exchange", value=str(asset_entry.get("exchange", "")).replace("_DOT_", ".")),
            StatCard(label="Timeframe", value=str(asset_entry.get("candles_timeframe", ""))),
        ]
        if "buy" in consensus:
            cards.append(StatCard(label="Buy ≥", value=str(consensus["buy"]), tint="buy"))
        if "sell" in consensus:
            cards.append(StatCard(label="Sell ≥", value=str(consensus["sell"]), tint="sell"))
        cards.append(StatCard(label="Strategies", value=str(len(asset_entry.get("strategies") or []))))
        return cards

    def _build_signal_window(self, asset_entry: Optional[dict]) -> Optional[SignalWindow]:
        if not asset_entry:
            return None
        consensus = asset_entry.get("consensus") or {}
        if "buy" not in consensus or "sell" not in consensus:
            return None
        return SignalWindow(min=0.05, sell=consensus["sell"], buy=consensus["buy"], max=10.0)

    def current_value(self, path: str) -> Any:
        return ConfigurationSchema.get_value(self.load_raw_config(), path)

    @staticmethod
    def _values_equivalent(current_value: Any, proposed_old_value: Any) -> bool:
        if isinstance(current_value, bool):
            if isinstance(proposed_old_value, bool):
                return current_value is proposed_old_value
            if isinstance(proposed_old_value, str):
                normalized_bool = proposed_old_value.strip().lower()
                return (normalized_bool == "true" and current_value is True) or (
                    normalized_bool == "false" and current_value is False
                )
            return False

        if isinstance(proposed_old_value, bool):
            return False

        if current_value == proposed_old_value:
            return True

        equivalent = False
        if isinstance(proposed_old_value, str):
            normalized = proposed_old_value.strip()
            if current_value is None:
                equivalent = normalized.lower() in {"null", "none", ""}
            elif isinstance(current_value, (int, float)):
                try:
                    equivalent = float(normalized) == float(current_value)
                except ValueError:
                    equivalent = False
        return equivalent

    def _reconcile_old_value(
            self,
            current_value: Any,
            change: ConfigChange,
            warnings: List[str],
            *,
            message_template: str,
    ) -> None:
        if self._values_equivalent(current_value, change.old_value):
            change.old_value = current_value
            return
        warnings.append(
            message_template.format(
                path=change.path,
                current=current_value,
                proposed=change.old_value,
            )
        )

    @staticmethod
    def _reconcile_remove_old_value(
            current_entry: dict,
            strategy_name: str,
            change: ConfigChange,
            errors: List[str],
            warnings: List[str],
    ) -> bool:
        if change.old_value is None:
            return True
        current_key = ConfigurationSchema.strategy_key(current_entry)
        if isinstance(change.old_value, str):
            supplied = change.old_value.strip()
            if supplied != current_key:
                errors.append(
                    f"Remove operation path '{change.path}' targets strategy "
                    f"'{strategy_name}', but old_value is '{supplied}'."
                )
                return False
            return True
        if isinstance(change.old_value, dict):
            proposed_key = ConfigurationSchema.strategy_key(change.old_value)
            if proposed_key and proposed_key != current_key:
                errors.append(
                    f"Remove operation path '{change.path}' targets strategy "
                    f"'{strategy_name}', but old_value targets '{proposed_key}'."
                )
                return False
            if current_entry != change.old_value:
                warnings.append(
                    f"Strategy '{change.path}' current configuration differs from the "
                    "proposed old_value; the removal has been rebased to the current strategy."
                )
            return True
        warnings.append(
            f"Strategy '{change.path}' current configuration differs from the "
            "proposed old_value; the removal has been rebased to the current strategy."
        )
        return True

    def _apply_structural_change(
            self,
            patched_config: dict,
            change: ConfigChange,
            errors: List[str],
            warnings: List[str],
    ) -> bool:
        asset_symbol, strategy_name = ConfigurationSchema.parse_strategy_path(change.path)
        if asset_symbol is None:
            errors.append(
                f"Operation '{change.operation}' is only supported on strategy paths "
                f"('assets.<SYMBOL>.strategies' or 'assets.<SYMBOL>.strategies.<NAME>'), got '{change.path}'."
            )
            return False

        if change.operation == "add":
            if not isinstance(change.new_value, dict):
                errors.append(f"Add operation on '{change.path}' requires a strategy object dict as new_value.")
                return False
            payload = dict(change.new_value)
            if strategy_name:
                raw_name = payload.get("name")
                if raw_name is None or (isinstance(raw_name, str) and not raw_name.strip()):
                    payload["name"] = strategy_name
                elif not isinstance(raw_name, str) or raw_name.strip() != strategy_name:
                    errors.append(
                        f"Add operation path '{change.path}' targets strategy '{strategy_name}', "
                        f"but new_value.name is '{raw_name}'."
                    )
                    return False
                else:
                    payload["name"] = strategy_name
            ok, err = ConfigurationSchema.add_strategy(patched_config, asset_symbol, payload)
            if not ok:
                errors.append(err)
                return False
            return True

        if change.operation == "remove":
            if not strategy_name:
                errors.append(
                    f"Remove operation requires a strategy name in path 'assets.<SYMBOL>.strategies.<NAME>', "
                    f"got '{change.path}'."
                )
                return False
            asset_entry = ConfigurationSchema.find_asset_entry(patched_config, asset_symbol)
            current_entry = (
                ConfigurationSchema.find_asset_strategy_entry(asset_entry, strategy_name)
                if asset_entry is not None
                else None
            )
            if current_entry is not None and not self._reconcile_remove_old_value(
                current_entry, strategy_name, change, errors, warnings
            ):
                return False
            ok, err = ConfigurationSchema.remove_strategy(patched_config, asset_symbol, strategy_name)
            if not ok:
                errors.append(err)
                return False
            return True

        return False

    def _apply_changes_to_patch(
            self,
            raw_config: dict,
            changes: List[ConfigChange],
            catalog_by_path: dict,
            errors: List[str],
            warnings: List[str],
    ) -> Tuple[dict, List[ConfigChange]]:
        patched_config = copy.deepcopy(raw_config)
        applied_changes: List[ConfigChange] = []

        for change in changes:
            if change.operation in ("add", "remove"):
                if self._apply_structural_change(patched_config, change, errors, warnings):
                    applied_changes.append(change)
                continue

            resolved_path = ConfigurationSchema.resolve_catalog_path(change.path, catalog_by_path)
            if resolved_path is None:
                errors.append(f"Unknown configuration path: {change.path}")
                continue
            field = catalog_by_path[resolved_path]
            if not field.mutable:
                errors.append(f"Field '{change.path}' is locked and cannot be changed.")
                continue
            if resolved_path != change.path:
                change.path = resolved_path

            current_value = ConfigurationSchema.get_value(raw_config, change.path)
            self._reconcile_old_value(
                current_value,
                change,
                warnings,
                message_template=(
                    "Field '{path}' current value ({current!r}) differs from the "
                    "proposed old_value ({proposed!r}); the patch has been rebased."
                ),
            )

            if not ConfigurationSchema.set_value(
                patched_config, change.path, change.new_value, allow_create=True
            ):
                errors.append(f"Failed to set value for '{change.path}'")
                continue

            applied_changes.append(change)

        return patched_config, applied_changes

    def _find_change_for_error_path(self, error_dot_path: str, applied_changes: List[ConfigChange]) -> Optional[str]:
        for change in applied_changes:
            if (
                    error_dot_path == change.path
                    or error_dot_path.startswith(change.path + ".")
                    or change.path.startswith(error_dot_path + ".")
            ):
                return change.path
        return None

    def _preexisting_error_keys(self, raw_config: dict) -> set:
        try:
            TRADING_CONFIG_ADAPTER.validate_python(raw_config)
        except ValidationError as validation_error:
            return {
                (tuple(pydantic_error.get("loc", ())), pydantic_error.get("type"))
                for pydantic_error in validation_error.errors()
            }
        return set()

    @staticmethod
    def _reported_error_value(pydantic_error: dict, patched_config: dict, change_path: str) -> Any:
        error_input = pydantic_error.get("input")
        if isinstance(error_input, (dict, list)):
            return ConfigurationSchema.get_value(patched_config, change_path)
        return error_input

    def _collect_wholesale_validation_errors(
            self,
            raw_config: dict,
            patched_config: dict,
            applied_changes: List[ConfigChange],
            errors: List[str],
            warnings: List[str],
    ) -> Optional[TradingConfig]:
        try:
            return TRADING_CONFIG_ADAPTER.validate_python(patched_config)
        except ValidationError as validation_error:
            preexisting_error_keys = self._preexisting_error_keys(raw_config)

            for pydantic_error in validation_error.errors():
                error_loc = tuple(pydantic_error.get("loc", ()))
                error_message = pydantic_error.get("msg", "invalid value")
                error_dot_path = self._loc_to_dot_path(error_loc, patched_config)
                matched_change_path = self._find_change_for_error_path(error_dot_path, applied_changes)

                if matched_change_path:
                    reported_value = self._reported_error_value(
                        pydantic_error, patched_config, matched_change_path
                    )
                    location_hint = "" if error_dot_path == matched_change_path else f" (at {error_dot_path})"
                    errors.append(
                        f"Field '{matched_change_path}' value {reported_value!r} "
                        f"violates constraint: {error_message}{location_hint}"
                    )
                elif (error_loc, pydantic_error.get("type")) in preexisting_error_keys:
                    warnings.append(
                        f"Field '{error_dot_path}' was already invalid before this proposal "
                        f"({error_message}); these changes leave it untouched."
                    )
                else:
                    errors.append(f"Field '{error_dot_path}': {error_message}")

            return None

    @staticmethod
    def _coerce_weight(raw: Any) -> Optional[float]:
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str):
            normalized = raw.replace(",", ".").strip()
            if not normalized:
                return None
            try:
                return float(normalized)
            except ValueError:
                return None
        return None

    @staticmethod
    def _normalize_change_values(validated_config: TradingConfig, changes: List[ConfigChange]) -> None:
        normalized_config = TRADING_CONFIG_ADAPTER.dump_python(validated_config, mode="json")
        for change in changes:
            if change.operation == "remove":
                continue
            if change.operation == "add":
                asset_symbol, path_strategy_name = ConfigurationSchema.parse_strategy_path(change.path)
                payload = change.new_value if isinstance(change.new_value, dict) else {}
                payload_name = payload.get("name")
                payload_class_name = payload.get("class_name")
                target_name = (
                    path_strategy_name
                    or (
                        payload_name.strip()
                        if isinstance(payload_name, str) and payload_name.strip()
                        else None
                    )
                    or (
                        payload_class_name.strip()
                        if isinstance(payload_class_name, str) and payload_class_name.strip()
                        else None
                    )
                )
                if asset_symbol and target_name:
                    normalized_strategy = ConfigurationSchema.get_value(
                        normalized_config,
                        f"assets.{asset_symbol}.strategies.{target_name}",
                    )
                    if isinstance(normalized_strategy, dict):
                        change.new_value = normalized_strategy
                continue
            normalized_value = ConfigurationSchema.get_value(normalized_config, change.path)
            if normalized_value is not None:
                change.new_value = normalized_value

    @staticmethod
    def _passing_subset_mask(weights: list[float], factor: float) -> int:
        total_weight = sum(weights)
        if total_weight <= 0:
            return 0
        mask = 0
        count = len(weights)
        for subset in range(1, 1 << count):
            true_weight = sum(weights[index] for index in range(count) if subset & (1 << index))
            false_weight = total_weight - true_weight
            if true_weight > 0 and (true_weight - factor * false_weight) >= -1e-12:
                mask |= 1 << subset
        return mask

    def _check_consensus_noop_warning(
            self,
            raw_config: dict,
            patched_config: dict,
            change: ConfigChange,
            warnings: List[str],
    ) -> None:
        parts = change.path.split(".")
        if len(parts) != 4 or parts[0] != "assets" or parts[2] != "consensus" or parts[3] not in {"buy", "sell"}:
            return
        old_factor = ConfigurationSchema.get_value(raw_config, change.path)
        new_factor = ConfigurationSchema.get_value(patched_config, change.path)
        if not isinstance(old_factor, (int, float)) or not isinstance(new_factor, (int, float)):
            return
        if isinstance(old_factor, bool) or isinstance(new_factor, bool) or float(old_factor) == float(new_factor):
            return

        asset_entry = ConfigurationSchema.find_asset_entry(patched_config, parts[1])
        if asset_entry is None:
            return
        action = "BUY" if parts[3] == "buy" else "SELL"
        weights = [
            coerced
            for strategy in asset_entry.get("strategies", []) or []
            if isinstance(strategy, dict)
            and strategy.get("enabled", True) is not False
            and str(strategy.get("action", "")).upper() == action
            and (coerced := ConfigurationService._coerce_weight(strategy.get("weight", 1.0))) is not None
        ]
        if not weights or len(weights) > 12:
            return

        old_f = float(old_factor)
        new_f = float(new_factor)
        if self._passing_subset_mask(weights, old_f) == self._passing_subset_mask(weights, new_f):
            old_pct = 100.0 * old_f / (1.0 + old_f)
            new_pct = 100.0 * new_f / (1.0 + new_f)
            warnings.append(
                f"Field '{change.path}' change ({old_f} -> {new_f}, quorum {old_pct:.1f}% -> {new_pct:.1f}%) "
                f"is a no-op with the {len(weights)} enabled {action} strategy/strategies "
                f"(weights={weights}); the exact same strategy combinations reach quorum."
            )

    @staticmethod
    def _check_strategy_expression_warnings(
            patched_config: dict,
            change: ConfigChange,
            warnings: List[str],
    ) -> None:
        parts = change.path.split(".")
        if len(parts) != 5 or parts[0] != "assets" or parts[2] != "strategies" or parts[4] != "expression":
            return
        if not isinstance(change.new_value, str) or not change.new_value.strip():
            return
        asset_entry = ConfigurationSchema.find_asset_entry(patched_config, parts[1])
        if asset_entry is None:
            return
        strategy = ConfigurationSchema.find_asset_strategy_entry(asset_entry, parts[3])
        if strategy is None or str(strategy.get("action", "")).upper() != "SELL":
            return

        expr_lower = " ".join(change.new_value.lower().split())
        if "position_qty" not in expr_lower:
            warnings.append(
                f"Field '{change.path}' defines a SELL expression without a 'position_qty' guard; "
                f"it will vote SELL even when no position is held."
            )

        if " or " in expr_lower and ("close >= sma(" in expr_lower or "close > sma(" in expr_lower):
            overlapping_buys = [
                str(entry.get("name", ""))
                for entry in asset_entry.get("strategies", []) or []
                if isinstance(entry, dict)
                and entry.get("enabled", True) is not False
                and str(entry.get("action", "")).upper() == "BUY"
                and isinstance(entry.get("expression"), str)
                and ("close > sma(" in " ".join(entry["expression"].lower().split())
                     or "close >= sma(" in " ".join(entry["expression"].lower().split()))
            ]
            if overlapping_buys:
                warnings.append(
                    f"Field '{change.path}' uses an 'or' bullish SMA trigger that overlaps enabled "
                    f"BUY strategy/strategies ({', '.join(overlapping_buys)}), which can cause immediate whipsaw exits."
                )

    def _collect_semantic_warnings(
            self,
            raw_config: dict,
            patched_config: dict,
            applied_changes: List[ConfigChange],
            warnings: List[str],
    ) -> None:
        for change in applied_changes:
            self._check_consensus_noop_warning(raw_config, patched_config, change, warnings)
            self._check_strategy_expression_warnings(patched_config, change, warnings)

    def _validate_resolved_strategies(
            self,
            validated_config: TradingConfig,
            applied_changes: List[ConfigChange],
            errors: List[str],
            warnings: List[str],
    ) -> None:
        touched_assets: set[str] = set()
        for change in applied_changes:
            parts = change.path.split(".")
            if len(parts) >= 3 and parts[0] == "assets" and parts[2] == "strategies":
                touched_assets.add(parts[1])

        if not touched_assets:
            return

        registry = self.get_strategy_registry()
        for asset in validated_config.assets:
            if asset.ticker_symbol not in touched_assets or not asset.enabled:
                continue
            enabled_actions: set[TradeAction] = set()
            for entry in asset.strategies or []:
                if not entry.enabled:
                    continue
                try:
                    resolved = StrategyResolver._resolve_entry(entry, registry, asset)  # pylint: disable=protected-access
                    if resolved.action is not None:
                        enabled_actions.add(resolved.action)
                except ValueError as exc:
                    errors.append(str(exc))

            if TradeAction.BUY not in enabled_actions:
                warnings.append(
                    f"Asset '{asset.ticker_symbol}' has no enabled BUY strategies after this proposal."
                )
            if TradeAction.SELL not in enabled_actions:
                warnings.append(
                    f"Asset '{asset.ticker_symbol}' has no enabled SELL strategies after this proposal."
                )

    def validate_proposal(self, proposal: ConfigurationProposal) -> ValidationResult:
        if not proposal.changes:
            return ValidationResult.failed(["Proposal contains no changes."])

        raw_config = self.load_raw_config()
        errors: List[str] = []
        warnings: List[str] = []

        catalog_by_path = {field.path: field for field in self.get_field_catalog()}

        patched_config, applied_changes = self._apply_changes_to_patch(
            raw_config, proposal.changes, catalog_by_path, errors, warnings
        )

        if applied_changes:
            validated_config = self._collect_wholesale_validation_errors(
                raw_config, patched_config, applied_changes, errors, warnings
            )
            if validated_config is not None:
                self._validate_resolved_strategies(validated_config, applied_changes, errors, warnings)
                self._normalize_change_values(validated_config, applied_changes)
            elif not errors:
                warnings.append(
                    "Proposed values could not be type-normalized because the configuration has "
                    "pre-existing validation errors; they will be written exactly as proposed."
                )
            if not errors:
                self._collect_semantic_warnings(raw_config, patched_config, applied_changes, warnings)

        return ValidationResult(valid=not errors, errors=errors, warnings=warnings)

    def _loc_to_dot_path(self, error_loc: Tuple[Any, ...], patched_config: dict) -> str:
        path_parts: List[str] = []
        current_node: Any = patched_config

        for loc_part in error_loc:
            if isinstance(loc_part, int) and isinstance(current_node, list):
                list_entry = current_node[loc_part] if 0 <= loc_part < len(current_node) else None
                entry_key = ConfigurationSchema.entry_key(list_entry) if isinstance(list_entry, dict) else ""
                path_parts.append(entry_key or str(loc_part))
                current_node = list_entry
                continue

            path_parts.append(str(loc_part))
            current_node = current_node.get(loc_part) if isinstance(current_node, dict) else None

        return ".".join(path_parts)

    def apply_proposal(self, proposal: ConfigurationProposal) -> Tuple[dict, List[str]]:
        raw_config = self.load_raw_config()
        patched_config = copy.deepcopy(raw_config)
        warnings: List[str] = []

        for change in proposal.changes:
            if change.operation in ("add", "remove"):
                structural_errors: List[str] = []
                self._apply_structural_change(patched_config, change, structural_errors, warnings)
                warnings.extend(structural_errors)
                continue
            current_value = ConfigurationSchema.get_value(raw_config, change.path)
            self._reconcile_old_value(
                current_value,
                change,
                warnings,
                message_template="Field '{path}' was rebased from {proposed!r} to its current value.",
            )
            ConfigurationSchema.set_value(
                patched_config, change.path, change.new_value, allow_create=True
            )

        try:
            validated_config = TRADING_CONFIG_ADAPTER.validate_python(patched_config)
        except ValidationError as validation_error:
            warnings.append(
                f"Applied configuration does not validate "
                f"({validation_error.error_count()} error(s)); call validate_proposal first."
            )
            return patched_config, warnings

        set_changes = [c for c in proposal.changes if c.operation == "set"]
        self._normalize_change_values(validated_config, set_changes)
        for change in set_changes:
            ConfigurationSchema.set_value(
                patched_config, change.path, change.new_value, allow_create=True
            )

        return patched_config, warnings

    def apply_proposal_to_vcs(
            self,
            proposal: ConfigurationProposal,
            author: str = "user",
            ref: str = "HEAD",
    ) -> Tuple[Any, List[str]]:
        if self._vcs is None:
            raise RuntimeError("ConfigurationService has no VCS backend configured.")

        if proposal.created_at and proposal.ttl_seconds:
            if time.time() - proposal.created_at > proposal.ttl_seconds:
                raise ValueError(
                    f"Configuration proposal '{proposal.summary}' has expired. "
                    f"Evidence must be refreshed against current market conditions."
                )

        if proposal.base_commit_hash:
            current_head = self._vcs.resolve_commit_hash(ref)
            base_hash = proposal.base_commit_hash.strip()
            matches_head = bool(
                current_head
                and (
                    current_head == base_hash
                    or (len(base_hash) >= 7 and current_head.startswith(base_hash))
                )
            )
            if not matches_head:
                raise VcsError(
                    f"Configuration has diverged from base commit '{proposal.base_commit_hash}' "
                    f"(current {ref} is '{current_head}')."
                )

        patched, warnings = self.apply_proposal(proposal)
        validated_config = TradingConfig.model_validate(patched)
        commit = self._vcs.commit(
            validated_config,
            author=author,
            message=proposal.summary,
            ref=ref,
        )
        return commit, warnings

    def render_proposed_diff(self, proposal: ConfigurationProposal, warnings: Optional[List[str]] = None) -> str:
        lines = [proposal.summary]
        for change in proposal.changes:
            lines.append(f"- {change.path}: {change.old_value!r} -> {change.new_value!r}")
            lines.append(f"    reason: {change.reason}")
        if proposal.risks:
            lines.append("Risks:")
            lines.extend(f"  - {risk}" for risk in proposal.risks)
        if proposal.expected_effect:
            lines.append(f"Expected effect: {proposal.expected_effect}")
        if warnings:
            lines.append("Warnings:")
            lines.extend(f"  - {warning}" for warning in warnings)
        return "\n".join(lines)

    def build_presentation(
            self,
            proposal: ConfigurationProposal,
            warnings: Optional[List[str]] = None,
            errors: Optional[List[str]] = None,
    ) -> ConfigurationPresentation:
        blocks: list[UIBlock] = [MarkdownBlock.from_text(proposal.summary)]
        if proposal.changes:
            blocks.append(
                ConfigurationDiffBlock(
                    prefix="Proposed changes",
                    changes=list(proposal.changes),
                )
            )
        if proposal.risks:
            blocks.append(MarkdownBlock.from_text("Risks:\n" + "\n".join(f"- {r}" for r in proposal.risks)))
        if proposal.expected_effect:
            blocks.append(MarkdownBlock.from_text(f"Expected effect: {proposal.expected_effect}"))
        if warnings:
            blocks.append(MarkdownBlock.from_text("Warnings:\n" + "\n".join(f"- {w}" for w in warnings)))
        if errors:
            blocks.append(
                MarkdownBlock.from_text(
                    "This proposal was rejected because it fails validation:\n"
                    + "\n".join(f"- {error}" for error in errors)
                )
            )
        else:
            blocks.append(ApprovalBlock.build())
        return ConfigurationPresentation(blocks=blocks)
