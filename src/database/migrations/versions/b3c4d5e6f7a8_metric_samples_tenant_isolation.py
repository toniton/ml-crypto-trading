"""add tenant isolation user_id column and RLS to metric_samples

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-12-20 16:25:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b3c4d5e6f7a8"
down_revision: Union[str, None] = "a2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_NAME = "metric_samples"
_POLICY_NAME = "tenant_isolation_metric_samples"
_USER_ID_INDEX = "ix_metric_samples_user_id"
_COMPOSITE_INDEX = "ix_metric_samples_user_metric_ts"


def upgrade() -> None:
    """Add user_id column, tenant indexes, and PostgreSQL RLS to metric_samples."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    columns = {col["name"] for col in inspector.get_columns(_TABLE_NAME)}
    if "user_id" not in columns:
        op.add_column(
            _TABLE_NAME,
            sa.Column(
                "user_id",
                sa.String(length=64),
                nullable=False,
                server_default="default",
            ),
        )

    existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE_NAME)}
    if _USER_ID_INDEX not in existing_indexes:
        op.create_index(_USER_ID_INDEX, _TABLE_NAME, ["user_id"])
    if _COMPOSITE_INDEX not in existing_indexes:
        op.create_index(
            _COMPOSITE_INDEX,
            _TABLE_NAME,
            ["user_id", "metric_id", "timestamp"],
        )

    if bind.dialect.name == "postgresql":
        expr = (
            "user_id = COALESCE("
            "NULLIF(current_setting('app.current_user_id', true), ''), 'default')"
        )
        op.execute(sa.text(f"ALTER TABLE {_TABLE_NAME} ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {_TABLE_NAME} FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {_POLICY_NAME} ON {_TABLE_NAME}"))
        op.execute(
            sa.text(
                f"CREATE POLICY {_POLICY_NAME} ON {_TABLE_NAME} "
                f"USING ({expr}) WITH CHECK ({expr})"
            )
        )


def downgrade() -> None:
    """Remove tenant isolation RLS policy, indexes, and user_id from metric_samples."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    if bind.dialect.name == "postgresql":
        op.execute(sa.text(f"DROP POLICY IF EXISTS {_POLICY_NAME} ON {_TABLE_NAME}"))
        op.execute(sa.text(f"ALTER TABLE {_TABLE_NAME} NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"ALTER TABLE {_TABLE_NAME} DISABLE ROW LEVEL SECURITY"))

    existing_indexes = {idx["name"] for idx in inspector.get_indexes(_TABLE_NAME)}
    if _COMPOSITE_INDEX in existing_indexes:
        op.drop_index(_COMPOSITE_INDEX, table_name=_TABLE_NAME)
    if _USER_ID_INDEX in existing_indexes:
        op.drop_index(_USER_ID_INDEX, table_name=_TABLE_NAME)

    columns = {col["name"] for col in inspector.get_columns(_TABLE_NAME)}
    if "user_id" in columns:
        op.drop_column(_TABLE_NAME, "user_id")
