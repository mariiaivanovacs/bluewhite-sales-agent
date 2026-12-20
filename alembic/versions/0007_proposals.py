"""proposals: предложение лиду, которое отправляется только после одобрения менеджера

Revision ID: 0007
"""

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.create_table(
        "proposals",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("lead_id", sa.Integer, sa.ForeignKey("leads.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("lang", sa.String(2), nullable=False, server_default="ru"),
        sa.Column("services", sa.JSON, nullable=False),
        sa.Column("goal", sa.Text),
        sa.Column("subject", sa.String(300), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("monthly_eur", sa.Integer, nullable=False, server_default="0"),
        sa.Column("once_eur", sa.Integer, nullable=False, server_default="0"),
        sa.Column("flags", sa.JSON, nullable=False),
        sa.Column("edited", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("decided_by", sa.String(40)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("email_message_id", sa.String(300)),
        sa.Column("error", sa.Text),
    )
    op.create_index("ix_proposals_lead_id", "proposals", ["lead_id"])


def downgrade() -> None:
    op.drop_index("ix_proposals_lead_id", "proposals")
    op.drop_table("proposals")
