"""identity: leads, channel_links, messages, lead_facts, handoff_tokens, verification_codes

Revision ID: 0002
"""

import sqlalchemy as sa

from alembic import op

revision = "0002"
down_revision = "0001"

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "leads",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("created_at", TS, server_default=sa.func.now()),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("merged_into", sa.Integer, sa.ForeignKey("leads.id")),
        sa.Column("possible_duplicate_of", sa.Integer, sa.ForeignKey("leads.id")),
        sa.Column("name", sa.String(120)),
        sa.Column("language", sa.String(5)),
    )
    op.create_table(
        "channel_links",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False, index=True),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("verified_at", TS, server_default=sa.func.now()),
        sa.UniqueConstraint("channel", "external_id", name="uq_channel_external"),
    )
    op.create_table(
        "messages",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False, index=True),
        sa.Column("created_at", TS, server_default=sa.func.now(), index=True),
        sa.Column("channel", sa.String(20), nullable=False),
        sa.Column("direction", sa.String(3), nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("meta", sa.JSON, nullable=False, server_default="{}"),
    )
    op.create_table(
        "lead_facts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False, index=True),
        sa.Column("key", sa.String(60), nullable=False),
        sa.Column("value", sa.Text, nullable=False),
        sa.Column("source", sa.String(20)),
        sa.Column("updated_at", TS, server_default=sa.func.now()),
        sa.UniqueConstraint("lead_id", "key", name="uq_lead_fact"),
    )
    op.create_table(
        "handoff_tokens",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False, index=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("target_channel", sa.String(20), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("used_at", TS),
    )
    op.create_table(
        "verification_codes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False, index=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("code_hash", sa.String(100), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("used_at", TS),
    )


def downgrade() -> None:
    for t in ("verification_codes", "handoff_tokens", "lead_facts", "messages", "channel_links", "leads"):
        op.drop_table(t)
