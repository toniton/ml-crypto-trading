from pydantic import BaseModel, Field


class ConsensusFactor(BaseModel):
    buy: float = Field(
        ge=0.05,
        le=10.0,
        description=(
            "Weighted odds ratio for BUY quorum (NOT a raw weight sum): required weighted vote "
            "share is factor / (1 + factor). Examples: 0.5 -> 33%, 1.0 -> 50%, 1.5 -> 60%, "
            "2.0 -> 67%; values >= 3.0 (>= 75%) rarely reach quorum."
        ),
        json_schema_extra={"mutable": True},
    )
    sell: float = Field(
        ge=0.05,
        le=10.0,
        description=(
            "Weighted odds ratio for SELL quorum (NOT a raw weight sum): required weighted vote "
            "share is factor / (1 + factor). Examples: 0.5 -> 33%, 1.0 -> 50%, 1.5 -> 60%, "
            "2.0 -> 67%; values >= 3.0 (>= 75%) rarely reach quorum."
        ),
        json_schema_extra={"mutable": True},
    )
