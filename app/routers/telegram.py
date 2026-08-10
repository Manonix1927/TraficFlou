"""
Вебхук Telegram-бота: приймає повідомлення від людей із сайту,
складає їх у Appeal/AppealMessage і сповіщає адміна про нові звернення.
"""

from datetime import datetime

from fastapi import APIRouter, Body, Header, HTTPException
from fastapi.responses import JSONResponse

from app.core.telegram import ADMIN_CHAT_ID, WEBHOOK_SECRET, send_message

router = APIRouter()


@router.post("/telegram/webhook")
def telegram_webhook(
    payload: dict = Body(...),
    x_telegram_bot_api_secret_token: str = Header(default=None),
):
    # Без цієї перевірки будь-хто в інтернеті міг би підкинути фейкове
    # "повідомлення" напряму POST-ом на цей ендпоінт.
    if not WEBHOOK_SECRET or x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(403)

    message = payload.get("message") or payload.get("edited_message")
    if not message:
        return JSONResponse({"ok": True})  # інші типи апдейтів (callback_query тощо) ігноруємо

    text = message.get("text")
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    chat_id = chat.get("id")
    if not chat_id or not text:
        return JSONResponse({"ok": True})

    from app.database import SessionLocal
    from app import models

    db = SessionLocal()
    try:
        appeal = (
            db.query(models.Appeal)
            .filter(models.Appeal.telegram_chat_id == chat_id)
            .first()
        )
        is_new = appeal is None
        reopened = appeal is not None and appeal.status == "closed"
        full_name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or None

        if appeal is None:
            appeal = models.Appeal(
                telegram_chat_id=chat_id,
                telegram_user_id=sender.get("id"),
                username=sender.get("username"),
                full_name=full_name,
            )
            db.add(appeal)
            db.flush()

        appeal.status = "open"
        # ловимо актуальні username/ім'я — могли змінитись з першого разу
        appeal.username = sender.get("username") or appeal.username
        appeal.full_name = full_name or appeal.full_name
        appeal.last_message_at = datetime.utcnow()

        db.add(models.AppealMessage(appeal_id=appeal.id, direction="in", text=text))
        db.commit()

        # Сповіщення адміну — тільки на нове/повторно відкрите звернення,
        # не на кожне повідомлення в межах уже відкритого діалогу.
        if (is_new or reopened) and ADMIN_CHAT_ID:
            who = f"@{appeal.username}" if appeal.username else (appeal.full_name or str(chat_id))
            send_message(ADMIN_CHAT_ID, f"🆕 Нове звернення від {who}:\n\n{text}")
    finally:
        db.close()

    return JSONResponse({"ok": True})
