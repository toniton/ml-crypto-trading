"""create exchange_credentials table

Revision ID: z1a2b3c4d5e6
Revises: y1a2b3c4d5e6
Create Date: 2026-12-13 03:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "z1a2b3c4d5e6"
down_revision: Union[str, None] = "y1a2b3c4d5e6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = inspector.get_table_names()
    if "exchange_credentials" in tables:
        return

    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    op.create_table(
        "exchange_credentials",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "user_id",
            sa.String(length=64),
            nullable=False,
            server_default="default",
        ),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("api_key", sa.Text(), nullable=True),
        sa.Column("secret_key", sa.Text(), nullable=True),
        sa.Column("private_key", sa.Text(), nullable=True),
        sa.Column("extra_config", json_type, nullable=False, server_default="{}"),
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
        sa.UniqueConstraint(
            "user_id",
            "provider",
            name="uq_exchange_credentials_user_provider",
        ),
    )
    op.create_index(
        "ix_exchange_credentials_user_id",
        "exchange_credentials",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_exchange_credentials_provider",
        "exchange_credentials",
        ["provider"],
        unique=False,
    )

    if bind.dialect.name == "postgresql":
        policy = "tenant_isolation_exchange_credentials"
        expr = (
            "user_id = COALESCE("
            "NULLIF(current_setting('app.current_user_id', true), ''), 'default')"
        )
        op.execute(sa.text("ALTER TABLE exchange_credentials ENABLE ROW LEVEL SECURITY"))
        op.execute(sa.text("ALTER TABLE exchange_credentials FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON exchange_credentials"))
        op.execute(
            sa.text(
                f"CREATE POLICY {policy} ON exchange_credentials "
                f"USING ({expr}) WITH CHECK ({expr})"
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "exchange_credentials" not in inspector.get_table_names():
        return

    if bind.dialect.name == "postgresql":
        policy = "tenant_isolation_exchange_credentials"
        op.execute(sa.text(f"DROP POLICY IF EXISTS {policy} ON exchange_credentials"))
        op.execute(sa.text("ALTER TABLE exchange_credentials NO FORCE ROW LEVEL SECURITY"))
        op.execute(sa.text("ALTER TABLE exchange_credentials DISABLE ROW LEVEL SECURITY"))

    op.drop_index("ix_exchange_credentials_provider", table_name="exchange_credentials")
    op.drop_index("ix_exchange_credentials_user_id", table_name="exchange_credentials")
    op.drop_table("exchange_credentials")
