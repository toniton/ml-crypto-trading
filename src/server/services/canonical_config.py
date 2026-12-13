from __future__ import annotations

from enum import Enum
import hashlib
import json
import re
from typing import Any, Optional


class CanonicalConfigService:
    """Static service for canonical configuration building, hashing, and validation."""

    @staticmethod
    def extract_asset_configuration(
            config_or_candidate: dict[str, Any],
            target_ticker: str,
    ) -> dict[str, Any]:
        if isinstance(config_or_candidate.get("assets"), list):
            for asset in config_or_candidate["assets"]:
                if isinstance(asset, dict):
                    sym = (
                        asset.get("ticker_symbol")
                        or f"{asset.get('base_ticker_symbol', '')}_{asset.get('quote_ticker_symbol', '')}".strip("_")
                    )
                    if sym == target_ticker:
                        return asset
            return {}
        return config_or_candidate

    @staticmethod
    def build_effective_config(  # pylint: disable=too-many-locals
            candidate: dict[str, Any],
            experiment: dict[str, Any],
            execution_spec: Optional[dict[str, Any]] = None,
            market_data_spec: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        exp_spec = experiment.get("spec") or {}
        ticker = (
            (market_data_spec or {}).get("ticker_symbol")
            or candidate.get("ticker_symbol")
            or experiment.get("ticker_symbol")
            or exp_spec.get("ticker_symbol")
            or "BTC_USD"
        )
        asset_cfg = CanonicalConfigService.extract_asset_configuration(candidate, ticker)

        raw_strategies = asset_cfg.get("strategies") or candidate.get("strategies") or []
        if not raw_strategies and (asset_cfg.get("strategy_weights") or candidate.get("strategy_weights")):
            weights = asset_cfg.get("strategy_weights") or candidate.get("strategy_weights")
            raw_strategies = [
                {"name": name, "weight": float(weight), "type": "EXPRESSION"}
                for name, weight in weights.items()
            ]

        canonical_strategies = [
            CanonicalConfigService._canonicalize_strategy(s)
            for s in raw_strategies
            if isinstance(s, dict)
        ]
        sorted_strategies = sorted(canonical_strategies, key=lambda s: s.get("name", ""))

        raw_consensus = (
            asset_cfg.get("consensus")
            or candidate.get("consensus")
            or exp_spec.get("consensus")
            or {"buy": 1.0, "sell": 1.0}
        )
        if isinstance(raw_consensus, dict):
            consensus = {
                "buy": float(raw_consensus.get("buy", 1.0)),
                "sell": float(raw_consensus.get("sell", 1.0)),
            }
        else:
            consensus = {"buy": 1.0, "sell": 1.0}

        scheduling = {
            "timeframe": (
                asset_cfg.get("candles_timeframe")
                or (market_data_spec or {}).get("timeframe")
                or exp_spec.get("candles_timeframe", "MIN1")
            ),
        }

        exec_spec = execution_spec or candidate.get("execution_spec") or exp_spec.get("execution_spec") or {}
        execution = {
            "initial_balance": float(exec_spec.get("initial_balance", 10000.0)),
            "fee_rate": float(exec_spec.get("fee_rate", 0.001)),
            "slippage_ticks": int(exec_spec.get("slippage_ticks", 1)),
        }

        raw_protection = (
            asset_cfg.get("guard_config")
            or asset_cfg.get("protection")
            or candidate.get("protection")
            or exp_spec.get("protection")
            or {
                "max_drawdown_limit_pct": 15.0,
                "circuit_breaker": True,
            }
        )
        if isinstance(raw_protection, dict):
            protection = {
                "circuit_breaker": bool(raw_protection.get("circuit_breaker", True)),
                "max_drawdown_limit_pct": float(raw_protection.get("max_drawdown_limit_pct", 15.0)),
            }
        else:
            protection = {
                "circuit_breaker": True,
                "max_drawdown_limit_pct": 15.0,
            }

        return {
            "asset": {
                "ticker_symbol": ticker,
            },
            "consensus": consensus,
            "execution": execution,
            "protection": protection,
            "scheduling": scheduling,
            "strategies": sorted_strategies,
        }

    @staticmethod
    def compute_hash(effective_config: dict[str, Any]) -> str:
        canonical_json = json.dumps(
            effective_config,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )
        return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()

    @staticmethod
    def validate_commit_hash(commit_hash: Optional[str]) -> bool:
        if not commit_hash or commit_hash.strip().upper() == "HEAD":
            return False
        clean = commit_hash.strip()
        return bool(re.match(r"^[0-9a-fA-F]{7,64}$", clean))

    @staticmethod
    def _normalize_regime_weights(raw_weights: Any) -> Optional[dict[str, float]]:
        """Normalize regime weight mapping keys and float values deterministically."""
        if not isinstance(raw_weights, dict) or not raw_weights:
            return None
        normalized: dict[str, float] = {}
        for key, weight_val in raw_weights.items():
            norm_key = (
                str(key.value)
                if isinstance(key, Enum)
                else str(key).strip().upper()
            )
            if not norm_key:
                continue
            parsed_val = (
                float(weight_val.replace(",", ".").strip())
                if isinstance(weight_val, str)
                else float(weight_val)
            )
            normalized[norm_key] = parsed_val
        return dict(sorted(normalized.items())) if normalized else None

    @staticmethod
    def _normalize_allowed_regimes(raw_regimes: Any) -> Optional[list[str]]:
        """Normalize allowed regime entries into a sorted, deduplicated list."""
        if not isinstance(raw_regimes, (list, tuple, set, frozenset)) or not raw_regimes:
            return None
        normalized: set[str] = set()
        for item in raw_regimes:
            norm_item = (
                str(item.value)
                if isinstance(item, Enum)
                else str(item).strip().upper()
            )
            if norm_item:
                normalized.add(norm_item)
        return sorted(normalized) if normalized else None

    @classmethod
    def _canonicalize_strategy(cls, raw_strategy: dict[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "name": str(raw_strategy.get("name", "")),
            "weight": float(raw_strategy.get("weight", 1.0)),
            "type": str(raw_strategy.get("type", "EXPRESSION")),
        }
        if "expression" in raw_strategy:
            entry["expression"] = str(raw_strategy["expression"])
        if "enabled" in raw_strategy:
            entry["enabled"] = bool(raw_strategy["enabled"])
        regime_weights = cls._normalize_regime_weights(
            raw_strategy.get("regime_weights")
        )
        if regime_weights is not None:
            entry["regime_weights"] = regime_weights
        allowed_regimes = cls._normalize_allowed_regimes(
            raw_strategy.get("allowed_regimes")
        )
        if allowed_regimes is not None:
            entry["allowed_regimes"] = allowed_regimes
        return entry
