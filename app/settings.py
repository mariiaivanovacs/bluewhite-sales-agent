"""Настройки. Секреты только из окружения; в коде и репозитории только имена."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
LOCAL_MAIL_HOSTS = {"mailserver", "localhost", "127.0.0.1"}   # только им можно без TLS
DEMO_MAILBOX = "demo-mailbox@bluewhite.demo"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    database_url: str = "postgresql+psycopg://bw:bw@127.0.0.1:5442/bw"
    seller: Literal["bluewhite", "automation"] = "bluewhite"   # кого представляет бот (app/seller.py)
    openai_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""
    manager_bot_token: str = ""       # отдельный бот для сотрудников агентства (клиенты его не видят)
    manager_chat_id: str = ""         # Telegram id менеджера (не секрет): уведомления и кнопки «Отправить»   # без @, появится в слайсе 5
    public_base_url: str = "http://127.0.0.1:8160"
    n8n_webhook_secret: str = ""
    crm_mode: Literal["mock", "n8n"] = "mock"   # n8n = настоящая отправка в HubSpot через сценарий n8n
    n8n_url: str = "http://n8n:5678"
    hubspot_portal_id: str = ""                  # не секрет: нужен для ссылки «Открыть в HubSpot»
    crm_min_score: int = 40
    crm_inline: bool = False                     # True = синхронно (тесты); иначе в фоне после ответа
    retention_days: int = 90                     # данные лида удаляются через 3 месяца тишины; 0 = не удалять
    messenger_mode: Literal["mock", "telegram"] = "mock"  # telegram = уведомления менеджеру в MANAGER_CHAT_ID
    calendar_mode: Literal["mock", "n8n"] = "mock"   # n8n = настоящий Cal.com через сценарий n8n
    cal_username: str = "maria0van"                  # не секрет: публичная встреча в Cal.com
    cal_event_slug: str = "bw-discovery"
    meeting_tz: str = "Europe/Riga"                  # часы агентства; если пояс лида неизвестен, время по Риге
    admin_password: str = ""    # панель /console: все права и аварийная пауза
    manager_password: str = ""  # панель /console: лиды, предложения, база знаний; оба пустые = открыта только локально

    # Почта (слайс 6): Gmail, пароль приложения только в .env. Бот читает только письма на mail_alias
    # local = тестовый почтовый сервер в docker compose: настоящие SMTP и IMAP, но наружу письма не уходят
    mail_mode: Literal["mock", "gmail", "local"] = "mock"
    mail_smtp_host: str = "smtp.gmail.com"
    mail_smtp_port: int = 587
    mail_imap_host: str = "imap.gmail.com"
    mail_imap_port: int = 993
    mail_tls: bool = True
    mail_address: str = ""
    mail_app_password: str = ""
    mail_alias: str = ""   # адрес с меткой: имя+bluewhite@домен; пусто = составим сами
    mail_display_name: str = "Blue White Agency · ассистент (демо)"
    mail_poll_seconds: int = 120

    @model_validator(mode="after")
    def _mail_server(self):
        if self.mail_mode == "local":   # адрес и пароль настоящего ящика на тестовый сервер не отправляем
            for name, value in {"mail_smtp_host": "mailserver", "mail_smtp_port": 3025,
                                "mail_imap_host": "mailserver", "mail_imap_port": 3143}.items():
                if name not in self.model_fields_set:
                    setattr(self, name, value)
            self.mail_address, self.mail_app_password, self.mail_tls = DEMO_MAILBOX, "local-test", False
        if self.mail_mode == "gmail" and self.mail_address:
            name, _, domain = self.mail_address.partition("@")
            self.mail_alias = self.mail_alias or f"{name}+bluewhite@{domain}"
            if self.mail_alias.lower() == self.mail_address.lower():
                raise ValueError("MAIL_ALIAS must differ from MAIL_ADDRESS: the bot must not read the whole inbox")
        else:
            self.mail_alias = ""
        if not self.mail_tls and not {self.mail_smtp_host, self.mail_imap_host} <= LOCAL_MAIL_HOSTS:
            raise ValueError("mail without TLS is allowed only for the local test server")
        return self

    integrations_mode: Literal["mock", "live"] = "mock"
    llm_daily_spend_limit_usd: float = 2.0
    rate_limit_per_ip_hour: int = 30
    rate_limit_per_lead_day: int = 60
    agent_paused: bool = False

    # Модели OpenAI (Responses API). Меняются одной настройкой, код от модели не зависит.
    primary_model: str = "gpt-6.2-sol"   # диалог и инструменты
    light_model: str = "gpt-6-luna"      # классификатор, FAQ, короткие задачи
    fallback_model: str = "gpt-6-luna"   # если основная недоступна


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_pricing() -> dict:
    return yaml.safe_load((ROOT / "config" / "pricing.yaml").read_text())
