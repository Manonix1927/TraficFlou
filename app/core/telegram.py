"""
Telegram Bot API: надсилання повідомлень і реєстрація вебхука.

Токен бота — секрет, тому береться ВИКЛЮЧНО зі змінної оточення
TELEGRAM_BOT_TOKEN (постав її на Railway). У git нічого схожого на
токен не потрапляє.
"""

import hashlib
import logging
import os

import requests

log = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")

# Чат(и), куди бот шле сповіщення про нові звернення (власник/адміни сайту).
# Можна вказати декілька через кому: "189486991,319075420".
ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "")
ADMIN_CHAT_IDS = [cid.strip() for cid in ADMIN_CHAT_ID.split(",") if cid.strip()]

# Telegram додає цей заголовок до кожного апдейта на вебхук — звіряємо,
# щоб відкидати підроблені запити. Виводиться з токена (а не рандомиться
# при кожному старті процесу), тому лишається стабільним між рестартами
# і збігається з тим, що ми передамо в setWebhook.
WEBHOOK_SECRET = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32] if BOT_TOKEN else ""


def _api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"


def send_message(chat_id, text: str) -> bool:
    """Надсилає повідомлення через бота. True — якщо Telegram підтвердив доставку."""
    if not BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN не задано — повідомлення не надіслано")
        return False
    try:
        r = requests.post(
            _api_url("sendMessage"),
            json={"chat_id": chat_id, "text": text},
            timeout=10,
        )
        return r.ok and r.json().get("ok", False)
    except Exception as e:
        log.error("Telegram sendMessage failed: %s", e)
        return False


def notify_admins(text: str) -> None:
    """Шле text усім ID з ADMIN_CHAT_IDS. Фейл одного не блокує решту."""
    for chat_id in ADMIN_CHAT_IDS:
        if not send_message(chat_id, text):
            log.warning("Не вдалося сповістити admin chat_id=%s", chat_id)


def set_webhook(base_url: str) -> dict:
    """
    Реєструє вебхук у Telegram. Викликається вручну адміном з панелі
    (не автоматично при старті сервера) — щоб не перехопити мовчки
    webhook, який вже може бути налаштований на щось інше.
    """
    if not BOT_TOKEN:
        return {"ok": False, "description": "TELEGRAM_BOT_TOKEN не задано"}
    url = base_url.rstrip("/") + "/telegram/webhook"
    try:
        r = requests.post(
            _api_url("setWebhook"),
            json={"url": url, "secret_token": WEBHOOK_SECRET, "allowed_updates": ["message"]},
            timeout=10,
        )
        return r.json()
    except Exception as e:
        return {"ok": False, "description": str(e)}
