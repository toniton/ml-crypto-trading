from __future__ import annotations


class RobinhoodSymbol:
    """Symbol format helpers for Robinhood Crypto API vs canonical symbols."""

    @staticmethod
    def to_api_symbol(symbol: str) -> str:
        """Convert internal/slash symbol (e.g. BTC_USD) to Robinhood format (BTC-USD)."""
        return symbol.strip().upper().replace("_", "-").replace("/", "-")

    @staticmethod
    def to_canonical_symbol(symbol: str) -> str:
        """Convert Robinhood/slash symbol (BTC-USD or BTC/USD) to canonical BTC_USD."""
        return symbol.strip().upper().replace("/", "_").replace("-", "_")

    @staticmethod
    def to_ccxt_symbol(symbol: str) -> str:
        """Convert internal/API symbol (BTC_USD or BTC-USD) to CCXT format (BTC/USD)."""
        return symbol.strip().upper().replace("_", "/").replace("-", "/")

    @staticmethod
    def extract_asset_code(symbol: str) -> str:
        """Return base asset ticker code from a trading pair symbol."""
        canonical = RobinhoodSymbol.to_canonical_symbol(symbol)
        return canonical.split("_", 1)[0]
