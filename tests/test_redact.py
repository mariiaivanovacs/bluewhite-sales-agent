"""Карты, пароли и ключи вырезаются до сохранения. Все номера здесь — публичные тестовые номера платёжных систем."""

import re

import pytest

from app import guards

VISA = "4242424242424242"


@pytest.mark.parametrize("text", [
    "4242 4242 4242 4242", "4242424242424242", "4242-4242-4242-4242", "4242.4242.4242.4242",
    "4242\u00a04242\u00a04242\u00a04242", "4242  4242  4242  4242",
    "4242 4242 4242 4242 12/28", "4242 4242 4242 4242 12/28 cvc 123", "4242424242424242 12/28 123",
    "4242-4242-4242-4242 12/28", "4242 4242 4242 4242 12 28 123", "42424242424242421228",
    "5555 5555 5555 4444 03/27 cvv 321", "378282246310005 12/28", "3782 822463 10005 12/28 1234",
    "2200 0000 0000 0004 срок 05/29", "4111 1111 1111 1111, exp 12/28", "4111 1111 1111 1111 до 12.2028, код 555",
    "+371 2000 0000 и 4242 4242 4242 4242", "1 4242 4242 4242 4242", "карта 4242 4242 4242 4242, 03/27, 321",
    "Спишите с 4242 4242 4242 4242 12/28 и ещё с 5555 5555 5555 4444 01/29",
])
def test_card_is_removed_in_every_format(text):
    out, kinds = guards.redact_sensitive(text)
    assert "card" in kinds, out
    digits = re.sub(r"\D", "", out)
    assert not re.search(r"4242424|1111111|5555444|822463|2200000", digits), out
    assert not re.search(r"\d\d\s?[/.]\s?\d\d", out), out          # и срок
    assert not re.search(r"\b(?:123|321|555|1234)\b", out), out     # и код


@pytest.mark.parametrize("text", [
    "Телефон +371 2000 0000, бюджет 1 200 €", "+7 916 123 45 67, +7 916 765 43 21", "ИНН 7707083893, ОГРН 1027700132195",
    "Бюджет 5 000 000 €, сделка 45 000 €, 12/28 запуск", "21.12.2026 14:30, потом 22.12.2026 15:00",
    "Мы в Pinterest и Instagram", "In our opinion, spinning mills are a good market", "Дальше shipping через Ригу",
    "4242 4242 4242 4241",  # не проходит контрольную сумму
])
def test_ordinary_numbers_and_words_stay(text):
    assert guards.redact_sensitive(text) == (text, [])


@pytest.mark.parametrize("text,secret", [
    ("пароль: Qwerty123!", "Qwerty123!"), ("my password is Qwerty123!", "Qwerty123!"), ("Password is: hunter22", "hunter22"),
    ("пароль это Qwerty123", "Qwerty123"), ("пароль от почты — Qwerty123", "Qwerty123"), ("пароль от почты Qwerty123", "Qwerty123"),
    ("password to the ad account is Sun-flower9", "Sun-flower9"), ("pwd=abc12345", "abc12345"), ("пароль qwerty", "qwerty"),
    ("PIN code 4821", "4821"), ("пин-код: 4821", "4821"), ("pin 4821", "4821"), ("cvv 321", "321"), ("CVC2: 321", "321"),
])
def test_password_is_removed(text, secret):
    out, kinds = guards.redact_sensitive("Здравствуйте! " + text + ", спасибо")
    assert "password" in kinds and secret not in out and out.endswith(", спасибо")
