"""create llm_token_budgets and llm_token_usage tables

Revision ID: a2b3c4d5e6f7
Revises: z1a2b3c4d5e6
Create Date: 2026-12-17 19:50:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a2b3c4d5e6f7"
down_revision: Union[str, None] = "z1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create llm_token_budgets and llm_token_usage tables with tenant RLS."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "llm_token_budgets" not in tables:
        op.create_table(
            "llm_token_budgets",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=False, server_default="default"),
            sa.Column("model_id", sa.String(length=128), nullable=False),
            sa.Column(
                "policy_mode",
                sa.String(length=32),
                nullable=False,
                server_default="enforced",
            ),
            sa.Column("daily_cost_limit", sa.Numeric(12, 6), nullable=True),
            sa.Column("monthly_cost_limit", sa.Numeric(12, 6), nullable=True),
            sa.Column("daily_token_limit", sa.BigInteger(), nullable=True),
            sa.Column("monthly_token_limit", sa.BigInteger(), nullable=True),
            sa.Column("max_input_tokens_per_request", sa.Integer(), nullable=True),
            sa.Column("max_output_tokens_per_request", sa.Integer(), nullable=True),
            sa.Column("warning_threshold_pct", sa.Integer(), nullable=False, server_default="80"),
            sa.Column("background_reserve_pct", sa.Integer(), nullable=False, server_default="20"),
            sa.Column(
                "enforcement_mode",
                sa.String(length=32),
                nullable=False,
                server_default="hard",
            ),
            sa.Column("custom_input_cost_per_1m", sa.Numeric(12, 6), nullable=True),
            sa.Column("custom_output_cost_per_1m", sa.Numeric(12, 6), nullable=True),
            sa.Column("custom_cached_input_cost_per_1m", sa.Numeric(12, 6), nullable=True),
            sa.Column("currency", sa.String(length=8), nullable=False, server_default="USD"),
            sa.Column(
                "created_timestamp",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "last_updated_timestamp",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("user_id", "model_id", name="uq_llm_token_budgets_user_model"),
        )
        op.create_index("ix_llm_token_budgets_user_id", "llm_token_budgets", ["user_id"])
        op.create_index("ix_llm_token_budgets_model_id", "llm_token_budgets", ["model_id"])

    if "llm_token_usage" not in tables:
        op.create_table(
            "llm_token_usage",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("user_id", sa.String(length=64), nullable=False, server_default="default"),
            sa.Column("reservation_id", sa.String(length=64), nullable=False),
            sa.Column("request_id", sa.String(length=64), nullable=False),
            sa.Column("model_id", sa.String(length=128), nullable=False),
            sa.Column("provider", sa.String(length=64), nullable=False),
            sa.Column("caller_source", sa.String(length=32), nullable=False, server_default="other"),
            sa.Column("agent_name", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("workflow", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("operation", sa.String(length=32), nullable=False, server_default="generate"),
            sa.Column("status", sa.String(length=16), nullable=False, server_default="reserved"),
            sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cached_input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("estimated_cost", sa.Numeric(14, 8), nullable=True),
            sa.Column("currency", sa.String(length=8), nullable=False, server_default="USD"),
            sa.Column("pricing_version", sa.String(length=32), nullable=False, server_default="unpriced"),
            sa.Column("is_estimated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_timestamp",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "last_updated_timestamp",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("reservation_id", name="uq_llm_token_usage_reservation_id"),
        )
        op.create_index("ix_llm_token_usage_user_id", "llm_token_usage", ["user_id"])
        op.create_index("ix_llm_token_usage_request_id", "llm_token_usage", ["request_id"])
        op.create_index("ix_llm_token_usage_model_id", "llm_token_usage", ["model_id"])
        op.create_index(
            "ix_llm_token_usage_user_model_created",
            "llm_token_usage",
            ["user_id", "model_id", "created_timestamp"],
        )
        op.create_index(
            "ix_llm_token_usage_user_status_expires",
            "llm_token_usage",
            ["user_id", "status", "expires_at"],
        )

    if bind.dialect.name == "postgresql":
        expr = (
            "user_id = COALESCE("
            "NULLIF(current_setting('app.current_user_id', true), ''), 'default')"
        )
        for table in ("llm_token_budgets", "llm_token_usage"):
            policy = f"tenant_isolation_{table}"
            op.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
            op.execute(sa.text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
            op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON {table}"))
            op.execute(
                sa.text(
                    f"CREATE POLICY {policy} ON {table} USING ({expr}) WITH CHECK ({expr})"
                )
            )


def downgrade() -> None:
    """Drop llm_token_usage and llm_token_budgets tables."""
    op.drop_table("llm_token_usage")
    op.drop_table("llm_token_budgets")
