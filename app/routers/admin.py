from fastapi import APIRouter, Depends, Request, Form, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy.orm import Session
from app.database import get_db
from app import models
from app.auth import get_current_user

router = APIRouter(prefix="/admin")
from app.core.templating import templates


def require_admin(user: models.User = Depends(get_current_user)) -> models.User:
    if not user.is_admin:
        raise HTTPException(403, "Forbidden")
    return user


# ── Users list ────────────────────────────────────────────────
@router.get("", response_class=HTMLResponse)
def admin_index(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    users = db.query(models.User).order_by(models.User.created_at.desc()).all()
    return templates.TemplateResponse("admin/users.html", {
        "request": request, "user": user, "users": users,
    })


# ── Payment orders ────────────────────────────────────────────
@router.get("/orders", response_class=HTMLResponse)
def admin_orders(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    orders = (
        db.query(models.PaymentOrder)
        .order_by(models.PaymentOrder.id.desc())
        .limit(200)
        .all()
    )
    return templates.TemplateResponse("admin/orders.html", {
        "request": request, "user": user, "orders": orders,
    })


@router.post("/orders/{oid}/confirm")
def confirm_order(
    oid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    """Підтвердження надходження коштів — нараховуємо кредити."""
    from datetime import datetime

    order = db.query(models.PaymentOrder).filter(models.PaymentOrder.id == oid).first()
    if not order:
        raise HTTPException(404)
    # Захист від подвійного нарахування при повторному сабміті
    if order.status == "paid":
        return RedirectResponse("/admin/orders", status_code=302)

    target = db.query(models.User).filter(models.User.id == order.user_id).first()
    if not target:
        raise HTTPException(404)

    target.credits = (target.credits or 0) + order.credits
    order.status = "paid"
    order.paid_at = datetime.utcnow()
    db.add(models.CreditTransaction(
        user_id=order.user_id,
        amount=order.credits,
        description=f"Оплата замовлення #{order.id} ({order.plan_name})",
    ))
    db.commit()
    return RedirectResponse("/admin/orders", status_code=302)


@router.post("/orders/{oid}/cancel")
def admin_cancel_order(
    oid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    order = db.query(models.PaymentOrder).filter(models.PaymentOrder.id == oid).first()
    if not order:
        raise HTTPException(404)
    if order.status == "pending":
        order.status = "cancelled"
        db.commit()
    return RedirectResponse("/admin/orders", status_code=302)


# ── Звернення (Telegram) ─────────────────────────────────────
@router.get("/appeals", response_class=HTMLResponse)
def admin_appeals(
    request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    from app.core.telegram import BOT_TOKEN

    appeals = (
        db.query(models.Appeal)
        .order_by(models.Appeal.last_message_at.desc())
        .all()
    )
    return templates.TemplateResponse("admin/appeals.html", {
        "request": request, "user": user, "appeals": appeals,
        "bot_configured": bool(BOT_TOKEN),
        "webhook_result": request.query_params.get("webhook_result"),
        "webhook_error": request.query_params.get("webhook_error"),
    })


@router.get("/appeals/{aid}", response_class=HTMLResponse)
def admin_appeal_detail(
    aid: int, request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    appeal = db.query(models.Appeal).filter(models.Appeal.id == aid).first()
    if not appeal:
        raise HTTPException(404)
    return templates.TemplateResponse("admin/appeal_detail.html", {
        "request": request, "user": user, "appeal": appeal,
    })


@router.post("/appeals/{aid}/reply")
def admin_appeal_reply(
    aid: int,
    text: str = Form(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    from app.core.telegram import send_message

    appeal = db.query(models.Appeal).filter(models.Appeal.id == aid).first()
    if not appeal:
        raise HTTPException(404)
    text = text.strip()
    if text:
        if not send_message(appeal.telegram_chat_id, text):
            raise HTTPException(502, "Не вдалося надіслати повідомлення в Telegram")
        db.add(models.AppealMessage(appeal_id=aid, direction="out", text=text, admin_id=user.id))
        db.commit()
    return RedirectResponse(f"/admin/appeals/{aid}", status_code=302)


@router.post("/appeals/{aid}/close")
def admin_appeal_close(
    aid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    appeal = db.query(models.Appeal).filter(models.Appeal.id == aid).first()
    if not appeal:
        raise HTTPException(404)
    appeal.status = "closed"
    db.commit()
    return RedirectResponse("/admin/appeals", status_code=302)


@router.post("/appeals/{aid}/reopen")
def admin_appeal_reopen(
    aid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    appeal = db.query(models.Appeal).filter(models.Appeal.id == aid).first()
    if not appeal:
        raise HTTPException(404)
    appeal.status = "open"
    db.commit()
    return RedirectResponse(f"/admin/appeals/{aid}", status_code=302)


@router.post("/telegram/setup-webhook")
def admin_setup_webhook(
    request: Request,
    user: models.User = Depends(require_admin),
):
    """
    Одноразова адмінська дія: реєструє URL цього сервера як вебхук бота.
    Базовий URL береться з PUBLIC_BASE_URL (постав на Railway), інакше —
    з хоста поточного запиту.

    Схему для фолбеку примусово ставимо на https: Railway (і будь-який
    проксі з TLS-термінацією) передає застосунку звичайний http-запит,
    тож request.url.scheme тут завжди буде "http", хоча зовні сайт віддає
    https. Telegram вебхук без https в будь-якому разі не прийме.
    """
    import os
    from app.core.telegram import set_webhook

    base = os.getenv("PUBLIC_BASE_URL") or str(request.base_url).replace("http://", "https://", 1)
    result = set_webhook(base)
    if result.get("ok"):
        return RedirectResponse("/admin/appeals?webhook_result=ok", status_code=302)
    error = result.get("description", "unknown error")
    return RedirectResponse(f"/admin/appeals?webhook_result=error&webhook_error={error}", status_code=302)


# ── User detail ───────────────────────────────────────────────
@router.get("/users/{uid}", response_class=HTMLResponse)
def admin_user(
    uid: int, request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    target = db.query(models.User).filter(models.User.id == uid).first()
    if not target:
        raise HTTPException(404)
    projects = db.query(models.Project).filter(models.Project.user_id == uid).all()
    return templates.TemplateResponse("admin/user_detail.html", {
        "request": request, "user": user, "target": target, "projects": projects,
    })


# ── Add credits ───────────────────────────────────────────────
@router.post("/users/{uid}/credits")
def add_credits(
    uid: int,
    amount: int = Form(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    target = db.query(models.User).filter(models.User.id == uid).first()
    if not target:
        raise HTTPException(404)
    target.credits += amount
    tx = models.CreditTransaction(
        user_id=uid,
        amount=amount,
        description=f"Admin добавил {amount} кредитов",
    )
    db.add(tx)
    db.commit()
    return RedirectResponse(f"/admin/users/{uid}", status_code=302)


# ── Delete user ───────────────────────────────────────────────
@router.post("/users/{uid}/delete")
def delete_user(
    uid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    if uid == user.id:
        raise HTTPException(400, "Cannot delete yourself")
    target = db.query(models.User).filter(models.User.id == uid).first()
    if not target:
        raise HTTPException(404)
    # projects → hit_logs and transactions are removed via ORM cascade
    db.delete(target)
    db.commit()
    return RedirectResponse("/admin", status_code=302)


# ── Toggle project ────────────────────────────────────────────
@router.post("/projects/{pid}/toggle")
def admin_toggle_project(
    pid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    project = db.query(models.Project).filter(models.Project.id == pid).first()
    if not project:
        raise HTTPException(404)
    if project.status == "active":
        project.status = "paused"
        project.pause_reason = "manual"
    else:
        project.status = "active"
        project.pause_reason = None
    db.commit()
    return RedirectResponse(f"/admin/users/{project.user_id}", status_code=302)


# ── Edit project ──────────────────────────────────────────────
@router.post("/projects/{pid}/update")
def admin_update_project(
    pid: int,
    daily_hits: int = Form(...),
    status: str = Form(...),
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    project = db.query(models.Project).filter(models.Project.id == pid).first()
    if not project:
        raise HTTPException(404)
    project.daily_hits = daily_hits
    project.status = status
    if status == "active":
        project.pause_reason = None
    elif status == "paused" and project.pause_reason is None:
        project.pause_reason = "manual"
    db.commit()
    return RedirectResponse(f"/admin/users/{project.user_id}", status_code=302)


# ── Delete project ────────────────────────────────────────────
@router.post("/projects/{pid}/delete")
def admin_delete_project(
    pid: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_admin),
):
    project = db.query(models.Project).filter(models.Project.id == pid).first()
    if not project:
        raise HTTPException(404)
    uid = project.user_id
    # hit_logs are removed via ORM cascade (Project.hit_logs delete-orphan)
    db.delete(project)
    db.commit()
    return RedirectResponse(f"/admin/users/{uid}", status_code=302)
