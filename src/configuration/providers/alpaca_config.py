from src.configuration.environment_config import AlpacaCredentials


class AlpacaConfig(AlpacaCredentials):
    """Configuration container for native Alpaca Markets API settings."""

    paper_rest_endpoint: str = "https://paper-api.alpaca.markets"
    live_rest_endpoint: str = "https://api.alpaca.markets"
    data_rest_endpoint: str = "https://data.alpaca.markets"
    paper_websocket_endpoint: str = "wss://paper-api.alpaca.markets/stream"
    live_websocket_endpoint: str = "wss://api.alpaca.markets/stream"
    data_websocket_endpoint: str = "wss://stream.data.alpaca.markets"
    trading_mode: str = "paper"
    data_feed: str = "iex"
    extended_hours: bool = False
