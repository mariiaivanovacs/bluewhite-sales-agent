"""живые обновления: база сама сообщает об изменениях (LISTEN/NOTIFY), индекс под ленту лида

Revision ID: 0009
"""

from alembic import op

revision = "0009"
down_revision = "0008"

LEAD_TABLES = ("messages", "lead_facts", "proposals", "email_messages")


def upgrade() -> None:
    # В сигнале только номер лида или слово: никакой переписки и секретов.
    # Postgres сам склеивает одинаковые сигналы внутри одной транзакции.
    op.execute("""
        CREATE FUNCTION bw_live() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE r record;
        BEGIN
          IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
          IF TG_TABLE_NAME = 'leads' THEN
            PERFORM pg_notify('bw_live', r.id::text);
          ELSIF TG_TABLE_NAME = 'kb_documents' THEN
            PERFORM pg_notify('bw_live', 'kb');
          ELSIF TG_TABLE_NAME = 'app_state' THEN
            IF r.key = 'agent_paused' THEN PERFORM pg_notify('bw_live', 'state'); END IF;
          ELSE
            IF TG_TABLE_NAME = 'email_messages' THEN PERFORM pg_notify('bw_live', 'mail'); END IF;
            IF r.lead_id IS NOT NULL THEN PERFORM pg_notify('bw_live', r.lead_id::text); END IF;
          END IF;
          RETURN NULL;
        END $$""")
    for t in (*LEAD_TABLES, "leads", "kb_documents", "app_state"):
        op.execute(f"CREATE TRIGGER bw_live AFTER INSERT OR UPDATE OR DELETE ON {t} "
                   "FOR EACH ROW EXECUTE FUNCTION bw_live()")
    op.create_index("ix_messages_lead_time", "messages", ["lead_id", "created_at", "id"])
    op.drop_index("ix_messages_lead_id", "messages")  # новый индекс начинается с lead_id и покрывает старый


def downgrade() -> None:
    op.create_index("ix_messages_lead_id", "messages", ["lead_id"])
    op.drop_index("ix_messages_lead_time", "messages")
    for t in (*LEAD_TABLES, "leads", "kb_documents", "app_state"):
        op.execute(f"DROP TRIGGER bw_live ON {t}")
    op.execute("DROP FUNCTION bw_live()")
