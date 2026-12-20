"""traces.request_id: все шаги одного хода агента под одним id

Revision ID: 0006
"""

import sqlalchemy as sa

from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.add_column("traces", sa.Column("request_id", sa.String(36)))
    op.create_index("ix_traces_request_id", "traces", ["request_id"])


def downgrade() -> None:
    op.drop_index("ix_traces_request_id", "traces")
    op.drop_column("traces", "request_id")
