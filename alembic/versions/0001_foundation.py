"""foundation: traces, usage_ledger, rate_events, pgvector

Revision ID: 0001
"""

import sqlalchemy as sa

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "traces",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("lead_id", sa.Integer, index=True),
        sa.Column("channel", sa.String(20)),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="ok"),
        sa.Column("model", sa.String(40)),
        sa.Column("latency_ms", sa.Integer),
        sa.Column("cost_usd", sa.Float),
        sa.Column("data", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("error", sa.Text),
    )
    op.create_table(
        "usage_ledger",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("day", sa.Date, index=True, nullable=False),
        sa.Column("model", sa.String(40), nullable=False),
        sa.Column("input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cache_read_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cache_write_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float, nullable=False, server_default="0"),
    )
    op.create_table(
        "rate_events",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("key", sa.String(120), index=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), index=True),
    )


def downgrade() -> None:
    op.drop_table("rate_events")
    op.drop_table("usage_ledger")
    op.drop_table("traces")
    # расширение vector не удаляем: на него опираются следующие миграции
