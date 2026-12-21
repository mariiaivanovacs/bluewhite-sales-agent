"""пауза по лиду, общие переключатели панели, документы базы знаний от менеджера

Revision ID: 0008
"""

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade() -> None:
    op.add_column("leads", sa.Column("paused_at", sa.DateTime(timezone=True)))
    op.create_table(
        "app_state",
        sa.Column("key", sa.String(60), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
        sa.Column("updated_by", sa.String(40)),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_table(
        "kb_documents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("source", sa.String(500), nullable=False, unique=True),
        sa.Column("format", sa.String(10), nullable=False),
        sa.Column("lang", sa.String(5), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("verified", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("dropped_lines", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.add_column("kb_chunks", sa.Column("document_id", sa.Integer,
                                         sa.ForeignKey("kb_documents.id", ondelete="CASCADE")))
    op.create_index("ix_kb_chunks_document_id", "kb_chunks", ["document_id"])


def downgrade() -> None:
    op.execute("DELETE FROM kb_chunks WHERE document_id IS NOT NULL")
    op.drop_index("ix_kb_chunks_document_id", "kb_chunks")
    op.drop_column("kb_chunks", "document_id")
    op.drop_table("kb_documents")
    op.drop_table("app_state")
    op.drop_column("leads", "paused_at")
