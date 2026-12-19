from typing import Optional

from src.configuration.environment_config import RobinhoodCredentials


class RobinhoodConfig(RobinhoodCredentials):
    """Configuration container for native Robinhood Crypto API settings."""

    rest_endpoint: Optional[str] = None
