from src.configuration.environment_config import IBKRCredentials


class IBKRConfig(IBKRCredentials):
    """Configuration container for Interactive Brokers TWS / IB Gateway settings."""

    host: str = "127.0.0.1"
    port: int = 4002
    client_id: int = 1
    trading_mode: str = "paper"
    market_data_type: int = 3
    use_settled_cash: bool = False
    readonly: bool = False
    managed_sidecar: bool = False
