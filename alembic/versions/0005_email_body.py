"""email_messages: тема, текст и статус письма — чтобы демо-ящик в панели показывал всю переписку

Revision ID: 0005
"""

import sqlalchemy as sa

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    op.add_column("email_messages", sa.Column("subject", sa.String(300)))
    op.add_column("email_messages", sa.Column("body", sa.Text))
    op.add_column("email_messages", sa.Column("in_reply_to", sa.String(300)))
    op.add_column("email_messages", sa.Column("status", sa.String(40), nullable=False, server_default="ok"))
    op.add_column("email_messages", sa.Column("simulated", sa.Boolean, nullable=False, server_default=sa.false()))
    op.alter_column("email_messages", "lead_id", nullable=True)  # письма без лида (автоответ, подделка) тоже видны


def downgrade() -> None:
    op.execute("DELETE FROM email_messages WHERE lead_id IS NULL")
    op.alter_column("email_messages", "lead_id", nullable=False)
    for c in ("simulated", "status", "in_reply_to", "body", "subject"):
        op.drop_column("email_messages", c)
