"""create promotion_policies table

Revision ID: y1a2b3c4d5e6
Revises: x1a2b3c4d5e6
Create Date: 2026-12-04 06:35:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "y1a2b3c4d5e6"
down_revision: Union[str, None] = "x1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = inspector.get_table_names()
    if "promotion_policies" in tables:
        return

    op.create_table(
        "promotion_policies",
        sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column(
            "user_id",
            sa.String(length=64),
            primary_key=True,
            nullable=False,
            server_default="default",
        ),
        sa.Column(
            "require_prior_backtest",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "require_paper_simulation",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "default_simulation_duration_minutes",
            sa.Integer(),
            nullable=False,
            server_default="1440",
        ),
        sa.Column(
            "min_trades",
            sa.Integer(),
            nullable=False,
            server_default="5",
        ),
        sa.Column(
            "max_drawdown_pct",
            sa.Float(),
            nullable=False,
            server_default="15.0",
        ),
        sa.Column(
            "require_baseline_comparison",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "min_return_vs_baseline_pct",
            sa.Float(),
            nullable=False,
            server_default="0.0",
        ),
        sa.Column(
            "require_telemetry",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "max_runtime_errors",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column(
            "updated_by",
            sa.String(length=64),
            nullable=False,
            server_default="system",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )

    if bind.dialect.name == "postgresql":
        policy = "tenant_isolation_promotion_policies"
        expr = (
            "user_id = COALESCE("
            "NULLIF(current_setting('app.current_user_id', true), ''), 'default')"
        )
        op.execute(sa.text("ALTER TABLE promotion_policies ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text("ALTER TABLE promotion_policies FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON promotion_policies"))
        op.execute(
            sa.text(
                f"CREATE POLICY {policy} ON promotion_policies "
                f"USING ({expr}) WITH CHECK ({expr})"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "promotion_policies" not in inspector.get_table_names():
        return

    if bind.dialect.name == "postgresql":
        policy = "tenant_isolation_promotion_policies"
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON promotion_policies"))
        op.execute(sa.text("ALTER TABLE promotion_policies NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text("ALTER TABLE promotion_policies DISABLE ROW LEVEL SECURITY"))

    op.drop_table("promotion_policies")
