"""add statistical validation gate columns to promotion_policies

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-25 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c4d5e6f7a8b9"
down_revision: Union[str, None] = "b3c4d5e6f7a8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_NAME = "promotion_policies"
_NEW_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "require_statistical_validation",
        sa.Boolean(),
        nullable=False,
        server_default=sa.false(),
    ),
    sa.Column(
        "min_effective_sample_size",
        sa.Float(),
        nullable=False,
        server_default="30.0",
    ),
    sa.Column(
        "min_deflated_sharpe_ratio",
        sa.Float(),
        nullable=False,
        server_default="0.95",
    ),
    sa.Column(
        "max_pbo",
        sa.Float(),
        nullable=False,
        server_default="0.5",
    ),
    sa.Column(
        "max_placebo_p_value",
        sa.Float(),
        nullable=False,
        server_default="0.05",
    ),
    sa.Column(
        "min_break_even_cost_multiplier",
        sa.Float(),
        nullable=False,
        server_default="1.5",
    ),
)


def upgrade() -> None:
    """Add statistical validation threshold columns to promotion_policies."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    existing_columns = {col["name"] for col in inspector.get_columns(_TABLE_NAME)}
    for column in _NEW_COLUMNS:
        if column.name not in existing_columns:
            op.add_column(_TABLE_NAME, column)


def downgrade() -> None:
    """Drop statistical validation threshold columns from promotion_policies."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    existing_columns = {col["name"] for col in inspector.get_columns(_TABLE_NAME)}
    for column in reversed(_NEW_COLUMNS):
        if column.name in existing_columns:
            op.drop_column(_TABLE_NAME, column.name)
