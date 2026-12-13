from __future__ import annotations

from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class ConfigChange(BaseModel):
    path: str = Field(description="Dot-separated config path, e.g. 'assets.BTC_USD.schedule'.")
    operation: Literal["set", "add", "remove"] = Field(
        default="set",
        description="Patch operation: 'set' updates a field, 'add' appends a strategy, 'remove' deletes a strategy.",
    )
    old_value: Any = Field(default=None, description="The current value of the field.")
    new_value: Any = Field(default=None, description="The proposed replacement value.")
    reason: str = Field(default="", description="Why this change is required to reach the user's goal.")


class ConfigurationProposal(BaseModel):
    summary: str = Field(description="Short human-readable summary of the proposal.")
    changes: list[ConfigChange] = Field(description="The patch entries to apply.")
    risks: list[str] = Field(default_factory=list, description="Potential downsides of the changes.")
    expected_effect: str = Field(
        default="",
        description="What behaviour change the user can expect once the proposal is applied.",
    )
    base_commit_hash: Optional[str] = Field(
        default=None,
        description="The VCS commit hash this proposal was generated against.",
    )
    created_at: Optional[float] = Field(
        default=None,
        description="Unix timestamp when this proposal was generated.",
    )
    ttl_seconds: Optional[int] = Field(
        default=86400,
        description="Time-to-live in seconds before the proposal expires (default: 24h).",
    )
