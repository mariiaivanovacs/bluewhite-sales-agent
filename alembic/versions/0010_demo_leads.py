"""демо-лиды: пометка на лиде (имя сценария). У таких лидов внешние системы всегда ненастоящие

Revision ID: 0010
"""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    op.add_column("leads", sa.Column("demo", sa.String(40), nullable=True))
    op.create_index("ix_traces_created_at", "traces", ["created_at"])  # лента «что агент сделал сам» за сутки


def downgrade() -> None:
    op.drop_index("ix_traces_created_at", "traces")
    op.drop_column("leads", "demo")
