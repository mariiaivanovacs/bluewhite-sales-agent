"""Почта через SMTP/IMAP: Gmail с паролем приложения или локальный тестовый сервер.
В Gmail бот ищет, скачивает и помечает прочитанными только письма на адрес с меткой (mail_alias).
Остальные письма ящика он не открывает, поэтому ящик может быть и личным."""

import email
import imaplib
import smtplib
import uuid
from email.message import EmailMessage as Mime
from email.utils import formataddr, getaddresses, make_msgid

from app.letters import LOGO, LOGO_CID


class GmailMailer:
    def __init__(self, st) -> None:
        self.address, self.password, self.name = st.mail_address, st.mail_app_password, st.mail_display_name
        if not (self.address and self.password):
            raise RuntimeError("MAIL_ADDRESS / MAIL_APP_PASSWORD are not set")
        self.smtp, self.imap = (st.mail_smtp_host, st.mail_smtp_port), (st.mail_imap_host, st.mail_imap_port)
        self.tls = st.mail_tls
        self.alias = st.mail_alias.lower()

    def _box(self) -> imaplib.IMAP4:
        return (imaplib.IMAP4_SSL if self.tls else imaplib.IMAP4)(*self.imap, timeout=20)

    def build(self, to: str, subject: str, body: str, reply_to_ids: list[str] | None = None,
              html: str | None = None) -> Mime:
        m = Mime()
        m["From"] = formataddr((self.name, self.address))
        m["To"] = to
        if self.alias:   # ответ клиента придёт на адрес с меткой
            m["Reply-To"] = formataddr((self.name, self.alias))
        m["Subject"] = subject
        m["Message-ID"] = make_msgid(idstring=uuid.uuid4().hex[:12], domain=self.address.split("@")[1])
        if reply_to_ids:
            m["In-Reply-To"] = reply_to_ids[-1]
            m["References"] = " ".join(reply_to_ids[-10:])
        m["Auto-Submitted"] = "auto-replied" if reply_to_ids else "auto-generated"  # чужие автоответчики молчат
        m.set_content(body)
        if html:
            m.add_alternative(html, subtype="html")
            if f"cid:{LOGO_CID}" in html:   # логотип внутри письма: внешние картинки почта часто прячет
                m.get_payload()[1].add_related(LOGO.read_bytes(), "image", "png", cid=f"<{LOGO_CID}>")
        return m

    def send(self, to: str, subject: str, body: str, thread_id: str | None = None,
             reply_to_ids: list[str] | None = None, html: str | None = None) -> dict:
        m = self.build(to, subject, body, reply_to_ids, html)
        with smtplib.SMTP(*self.smtp, timeout=20) as s:
            if self.tls:
                s.starttls()
            s.login(self.address, self.password)
            s.send_message(m)
        return {"message_id": m["Message-ID"], "thread_id": thread_id}

    def fetch_unseen(self, limit: int = 20) -> list[email.message.Message]:
        """Новые письма из «Входящих». Прочитанными их помечает mark_seen, когда письмо уже сохранено у нас:
        если сервер упадёт посередине, письмо останется новым и придёт в следующий раз."""
        out = []
        with self._box() as box:
            box.login(self.address, self.password)
            box.select("INBOX")
            only = ("TO", f'"{self.alias}"') if self.alias else ()
            _, data = box.uid("SEARCH", None, "UNSEEN", *only)
            for uid in data[0].split()[:limit]:
                _, msg = box.uid("FETCH", uid, "(BODY.PEEK[])")
                raw = next((part[1] for part in msg if isinstance(part, tuple)), None)
                if raw is None:
                    continue  # письмо удалили между поиском и чтением
                m = email.message_from_bytes(raw)
                if self.alias and not self._to_alias(m):
                    continue
                m.bw_uid = uid
                out.append(m)
        return out

    def _to_alias(self, m: email.message.Message) -> bool:
        """Поиск на сервере приблизительный, поэтому получателя сверяем ещё раз."""
        return self.alias in {a.lower() for _, a in getaddresses(m.get_all("To", []))}

    def mark_seen(self, messages: list[email.message.Message]) -> None:
        uids = [m.bw_uid for m in messages if getattr(m, "bw_uid", None)]
        if not uids:
            return
        with self._box() as box:
            box.login(self.address, self.password)
            box.select("INBOX")
            box.uid("STORE", b",".join(uids).decode(), "+FLAGS", "(\\Seen)")
