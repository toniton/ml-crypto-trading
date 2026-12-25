from __future__ import annotations

from decimal import Decimal
from typing import Optional

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ApplicationConfig(BaseSettings):
    backtest_mode: bool = Field(default=False, alias="backtest-mode")
    backtest_initial_balance: Decimal = Field(default=Decimal("10000.0"))
    backtest_tick_delay: float = Field(default=0.0)
    trading_config_filepath: str = Field(alias="assets-conf")
    historical_data_dir_path: Optional[str] = Field(default=None, alias="backtest-source")
    simulated: bool = Field(default=False, alias="simulated")
    seed_demo_data: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "seed_demo_data",
            "seed-demo-data",
            "SEED_DEMO_DATA",
        ),
    )
    secret_provider: str = Field(
        default="auto",
        validation_alias=AliasChoices(
            "secret_provider",
            "secret-provider",
            "SECRET_PROVIDER",
        ),
    )
    gcp_project_id: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "gcp_project_id",
            "gcp-project-id",
            "GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
        ),
    )
    demo_llm_model_id: str = Field(
        default="gemini-3-flash",
        validation_alias=AliasChoices(
            "demo_llm_model_id",
            "demo-llm-model-id",
            "DEMO_LLM_MODEL_ID",
        ),
    )
    headless: bool = Field(default=False, alias="headless")
    backtest_latency_ms: float = Field(default=500.0, alias="backtest-latency-ms")
    backtest_slippage_ticks: int = Field(default=2, alias="backtest-slippage-ticks")
    backtest_fee_rate: float = Field(default=0.001, alias="backtest-fee-rate")
    api_host: str = Field(
        default="0.0.0.0",
        validation_alias=AliasChoices("api_host", "api-host", "host", "HOST", "API_HOST"),
    )
    api_port: int = Field(
        default=8000,
        validation_alias=AliasChoices("api_port", "api-port", "port", "PORT", "API_PORT"),
    )
    market_data_snapshot_path: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "market_data_snapshot_path",
            "market-data-snapshot-path",
            "MARKET_DATA_SNAPSHOT_PATH",
        ),
    )

    model_config = SettingsConfigDict(
        cli_parse_args=True,
        populate_by_name=True,
        extra='ignore'
    )

    @model_validator(mode='after')
    def validate_modes(self) -> ApplicationConfig:
        if self.simulated and self.backtest_mode:
            raise ValueError('Cannot enable both simulated and backtest-mode at the same time')

        if self.seed_demo_data and not self.simulated:
            raise ValueError('seed-demo-data can only be enabled when simulated=true')

        if self.backtest_mode and not self.historical_data_dir_path:
            raise ValueError('backtest-source is required when backtest-mode is enabled')

        if self.simulated:
            # Simulated mode is not backtest mode, but keep the backtest data
            # source so the agent can run backtests on demand.
            self.backtest_mode = False
            self.backtest_tick_delay = 0.0

        return self
