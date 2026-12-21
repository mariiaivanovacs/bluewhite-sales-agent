"""Gmail через SMTP/IMAP и пароль приложения отдельного демо-ящика. Никаких личных ящиков."""

import email
import imaplib
import smtplib
import uuid
from email.message import EmailMessage as Mime
from email.utils import formataddr, make_msgid

SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 587
IMAP_HOST = "imap.gmail.com"


class GmailMailer:
    def __init__(self, st) -> None:
        self.address, self.password, self.name = st.mail_address, st.mail_app_password, st.mail_display_name
        if not (self.address and self.password):
            raise RuntimeError("MAIL_ADDRESS / MAIL_APP_PASSWORD are not set")

    def build(self, to: str, subject: str, body: str, reply_to_ids: list[str] | None = None) -> Mime:
        m = Mime()
        m["From"] = formataddr((self.name, self.address))
        m["To"] = to
        m["Subject"] = subject
        m["Message-ID"] = make_msgid(idstring=uuid.uuid4().hex[:12], domain=self.address.split("@")[1])
        if reply_to_ids:
            m["In-Reply-To"] = reply_to_ids[-1]
            m["References"] = " ".join(reply_to_ids[-10:])
        m["Auto-Submitted"] = "auto-replied" if reply_to_ids else "auto-generated"  # чужие автоответчики молчат
        m.set_content(body)
        return m

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None,
             reply_to_ids: list[str] | None = None) -> dict:
        m = self.build(to, subject, body, reply_to_ids)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(self.address, self.password)
            s.send_message(m)
        return {"message_id": m["Message-ID"], "thread_id": thread_id}

    def fetch_unseen(self, limit: int = 20) -> list[email.message.Message]:
        """Новые письма из «Входящих». Прочитанными их помечает mark_seen, когда письмо уже сохранено у нас:
        если сервер упадёт посередине, письмо останется новым и придёт в следующий раз."""
        out = []
        with imaplib.IMAP4_SSL(IMAP_HOST, timeout=20) as box:
            box.login(self.address, self.password)
            box.select("INBOX")
            _, data = box.uid("SEARCH", None, "UNSEEN")
            for uid in data[0].split()[:limit]:
                _, msg = box.uid("FETCH", uid, "(BODY.PEEK[])")
                raw = next((part[1] for part in msg if isinstance(part, tuple)), None)
                if raw is None:
                    continue  # письмо удалили между поиском и чтением
                m = email.message_from_bytes(raw)
                m.bw_uid = uid
                out.append(m)
        return out

    def mark_seen(self, messages: list[email.message.Message]) -> None:
        uids = [m.bw_uid for m in messages if getattr(m, "bw_uid", None)]
        if not uids:
            return
        with imaplib.IMAP4_SSL(IMAP_HOST, timeout=20) as box:
            box.login(self.address, self.password)
            box.select("INBOX")
            box.uid("STORE", b",".join(uids).decode(), "+FLAGS", "(\\Seen)")
