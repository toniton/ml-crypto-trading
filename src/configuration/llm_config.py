from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict, YamlConfigSettingsSource

from api.interfaces.asset_schedule import AssetSchedule
from src.configuration.helpers.yaml_config_settings_source import CustomYamlConfigSettingsSource


class LlmProvider(str, Enum):
    OLLAMA = "ollama"
    DEEPSEEK = "deepseek"
    GEMINI = "gemini"
    GROQ = "groq"
    OPENCODE = "opencode"


class LlmPricingConfig(BaseModel):
    input_cost_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    output_cost_per_1m: Decimal = Field(default=Decimal("0"), ge=0)
    cached_input_cost_per_1m: Optional[Decimal] = Field(default=None, ge=0)
    reasoning_cost_per_1m: Optional[Decimal] = Field(default=None, ge=0)
    currency: str = Field(default="USD", max_length=8)
    pricing_version: str = Field(default="2026-12", max_length=32)

    model_config = SettingsConfigDict(extra="ignore")


class LlmBudgetDefaultConfig(BaseModel):
    policy_mode: Literal["inherit", "enforced", "unlimited", "disabled"] = "inherit"
    daily_cost_limit: Optional[Decimal] = Field(default=None, ge=0)
    monthly_cost_limit: Optional[Decimal] = Field(default=None, ge=0)
    daily_token_limit: Optional[int] = Field(default=None, ge=1)
    monthly_token_limit: Optional[int] = Field(default=None, ge=1)
    max_input_tokens_per_request: Optional[int] = Field(default=None, ge=1)
    max_output_tokens_per_request: Optional[int] = Field(default=None, ge=1)
    warning_threshold_pct: int = Field(default=80, ge=1, le=100)
    background_reserve_pct: int = Field(default=20, ge=0, le=90)
    enforcement_mode: Literal["hard", "soft", "fallback_local"] = "hard"

    model_config = SettingsConfigDict(extra="ignore")


class ToolConfig(BaseModel):
    name: str = Field(description="Unique tool identifier.")
    enabled: bool = Field(default=True, description="Whether this tool is active.")
    category: str = Field(default="general", description="Tool category (e.g. market, trading, analysis).")
    description: str = Field(default="", description="Human-readable description of tool capabilities.")

    model_config = SettingsConfigDict(extra="ignore")


class ToolRegistryConfig(BaseModel):
    bot_tools: list[ToolConfig] = Field(default_factory=list, description="Tools accessible by the bot.")

    model_config = SettingsConfigDict(extra="ignore")


class LlmModelConfig(BaseModel):
    id: Optional[str] = Field(default=None, description="Unique model identifier slug.")
    name: str = Field(description="Logical or display name used to select the model.")
    provider: LlmProvider = LlmProvider.OLLAMA
    model_name: str = Field(description="Provider-specific model identifier.")
    api_base_url: Optional[str] = Field(
        default=None,
        description="Provider endpoint override. If unset, the provider's default is used.",
    )
    temperature: float = 0.0
    timeout: Optional[float] = Field(default=None, description="Request timeout in seconds.")
    max_tokens: Optional[int] = Field(default=None, description="Maximum output tokens for generation.")
    keep_alive: Optional[str] = Field(
        default=None,
        description="Keep-alive window for local Ollama models.",
    )
    capabilities: list[str] = Field(default_factory=list, description="tools, reasoning, vision.")
    roles: list[str] = Field(default_factory=list, description="Reserved; not supported yet.")
    requires_api_key: bool = Field(default=True, description="Whether this model requires an API key secret.")
    api_key_env: Optional[str] = Field(
        default=None,
        description="Environment variable holding the API key. Falls back to the provider-specific env var.",
    )
    default: bool = Field(default=False, description="Selects this model when no name is given.")
    pricing: Optional[LlmPricingConfig] = Field(
        default=None,
        description="Optional per-million-token pricing table in USD.",
    )
    default_budget: Optional[LlmBudgetDefaultConfig] = Field(
        default=None,
        description="Optional YAML fallback budget policy for this model.",
    )

    model_config = SettingsConfigDict(extra="ignore")

    @property
    def model_id(self) -> str:
        return self.id or self.name


class LlmConfig(BaseSettings):
    """Infrastructure configuration for the AI subsystem.

    Describes available models and providers; it carries no trading behavior.
    """

    schedule: AssetSchedule = AssetSchedule.EVERY_HOUR
    models: list[LlmModelConfig] = Field(default_factory=list)
    tools: ToolRegistryConfig = Field(default_factory=ToolRegistryConfig)
    default_budget: Optional[LlmBudgetDefaultConfig] = Field(default=None)
    pricing_version: str = Field(default="2026-12")

    _yaml_file: str = "src/configuration/llm.yaml"
    model_config = SettingsConfigDict(
        yaml_file=_yaml_file,
        yaml_file_encoding="utf-8",
        env_file=".env",
        env_nested_delimiter="__",
        nested_model_default_partial_update=True,
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
    ):
        return (
            env_settings, dotenv_settings, YamlConfigSettingsSource(settings_cls),
            CustomYamlConfigSettingsSource(init_settings, settings_cls)
        )

    @property
    def default_model(self) -> LlmModelConfig:
        for model in self.models:
            if model.default:
                return model
        return self.models[0] if self.models else LlmModelConfig(
            id="default", name="default", provider=LlmProvider.OLLAMA, model_name="llama3.2"
        )

    def get_model(self, identifier: str) -> LlmModelConfig:
        for model in self.models:
            if identifier in (model.id, model.name):
                return model
        if not self.models and identifier == "default":
            return self.default_model
        raise ValueError(f"Model '{identifier}' not registered in the LLM configuration.")

    def is_tool_enabled(self, tool_name: str) -> bool:
        for tool in self.tools.bot_tools:  # pylint: disable=no-member
            if tool.name == tool_name:
                return tool.enabled
        return True
