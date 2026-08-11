"""
Баланс і поповнення: вибір плану → замовлення → реквізити ФОП.

Оплата ручна (переказ на рахунок ФОП), тому кредити нараховує адмін
після підтвердження надходження коштів — див. admin.confirm_order.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy.orm import Session

from app import models
from app.auth import get_current_user
from app.core.i18n import resolve_lang
from app.core.plans import (
    CURRENCY,
    CURRENCY_SYMBOL,
    FOP_REQUISITES,
    PLANS,
    base_price,
    discount_percent,
    final_price,
    get_plan,
    plan_name,
    requisites_ready,
)
from app.core.templating import templates
from app.database import get_db

router = APIRouter()


def _localized_plans(lang: str) -> list:
    """Плани з підставленими під мову назвами та розрахованими цінами."""
    return [
        {
            "key": p["key"],
            "name": plan_name(p, lang),
            "credits": p["credits"],
            "popular": p.get("popular", False),
            "base_price": base_price(p),
            "price": final_price(p),
            "discount_percent": discount_percent(p),
            # ціна за 1000 кредитів після знижки — щоб було видно вигоду більших планів
            "per_1k": round(final_price(p) / (p["credits"] / 1000), 2),
        }
        for p in PLANS
    ]


def _pending_order(db: Session, user_id: int):
    """Активна (ще не оплачена й не скасована) заявка користувача, якщо є."""
    return (
        db.query(models.PaymentOrder)
        .filter(models.PaymentOrder.user_id == user_id, models.PaymentOrder.status == "pending")
        .order_by(models.PaymentOrder.id.desc())
        .first()
    )


@router.get("/billing", response_class=HTMLResponse)
def billing_page(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    lang = resolve_lang(request)
    orders = (
        db.query(models.PaymentOrder)
        .filter(models.PaymentOrder.user_id == user.id)
        .order_by(models.PaymentOrder.id.desc())
        .limit(20)
        .all()
    )
    return templates.TemplateResponse("billing.html", {
        "request": request,
        "user": user,
        "plans": _localized_plans(lang),
        "orders": orders,
        "pending_order": _pending_order(db, user.id),
        "currency": CURRENCY,
        "symbol": CURRENCY_SYMBOL,
    })


@router.post("/billing/order")
def create_order(
    request: Request,
    plan_key: str = Form(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    plan = get_plan(plan_key)
    if not plan:
        raise HTTPException(400, "Невідомий план")

    # Одна активна заявка на користувача одночасно — заявки в статусі
    # "Зараховано"/"Скасовано" не заважають, тільки "pending". Перевірка
    # тут дублює клієнтську (кнопки вимкнені), бо форму можна відправити
    # напряму POST-ом повз задизейблені кнопки.
    existing = _pending_order(db, user.id)
    if existing:
        return RedirectResponse(f"/billing/order/{existing.id}", status_code=302)

    lang = resolve_lang(request)
    order = models.PaymentOrder(
        user_id=user.id,
        plan_key=plan["key"],
        plan_name=plan_name(plan, lang),
        credits=plan["credits"],
        amount=final_price(plan),
        currency=CURRENCY,
        status="pending",
    )
    db.add(order)
    db.commit()

    from app.core.telegram import notify_admins
    notify_admins(
        f"💳 Нова заявка на оплату №{order.id}: {user.email} (ID {user.public_id})\n"
        f"{order.plan_name} — {order.credits} кредитів на {order.amount} {order.currency}"
    )

    return RedirectResponse(f"/billing/order/{order.id}", status_code=302)


@router.get("/billing/order/{order_id}", response_class=HTMLResponse)
def order_page(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    order = db.query(models.PaymentOrder).filter(
        models.PaymentOrder.id == order_id,
        models.PaymentOrder.user_id == user.id,
    ).first()
    if not order:
        raise HTTPException(404)

    return templates.TemplateResponse("billing_order.html", {
        "request": request,
        "user": user,
        "order": order,
        "requisites": FOP_REQUISITES,
        "requisites_ready": requisites_ready(),
        "symbol": CURRENCY_SYMBOL,
    })


@router.post("/billing/order/{order_id}/cancel")
def cancel_order(
    order_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    order = db.query(models.PaymentOrder).filter(
        models.PaymentOrder.id == order_id,
        models.PaymentOrder.user_id == user.id,
    ).first()
    if not order:
        raise HTTPException(404)
    # Оплачене замовлення скасувати не можна — кредити вже нараховані
    if order.status == "pending":
        order.status = "cancelled"
        db.commit()
    return RedirectResponse("/billing", status_code=302)
