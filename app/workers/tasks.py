"""
Celery tasks — отправка GA4 хитов для активных проектов.
Запускается каждую минуту через beat.
"""

import math
import random
import logging
from datetime import datetime, time as dtime
from concurrent.futures import ThreadPoolExecutor, as_completed
from app.workers.celery_app import celery
from app.core.gcollect import send_hit, pick_weighted

log = logging.getLogger(__name__)


@celery.task
def dispatch_hits():
    """Главная задача: берёт все активные проекты и отправляет порцию хитов."""
    from app.database import SessionLocal
    from app import models
    from sqlalchemy import func as sqlfunc

    db = SessionLocal()
    try:
        # Начало текущих суток и доля суток, которая уже прошла (UTC —
        # в нём же celery beat и server_default у HitLog.created_at)
        now = datetime.utcnow()
        day_start = datetime.combine(now.date(), dtime.min)
        elapsed_fraction = (now - day_start).total_seconds() / 86400.0

        projects = (
            db.query(models.Project)
            .filter(models.Project.status == "active")
            .all()
        )
        for project in projects:
            user = db.query(models.User).filter(models.User.id == project.user_id).first()
            if not user or user.credits <= 0:
                # Пауза если кредиты закончились — отдельная причина от ручной
                # паузы, чтобы можно было показать клиенту точную причину
                project.status = "paused"
                project.pause_reason = "credits"
                db.commit()
                continue

            # Пропускаем проекты без источников/гео — иначе pick_weighted упадёт
            if not project.sources or not project.geo:
                continue

            # Самокорректирующийся темп: сравниваем фактически отправленное
            # с начала суток с целевым темпом и досылаем разницу. Так фейлы
            # прокси и пропущенные тики beat не уменьшают дневной итог.
            sent_today = (
                db.query(sqlfunc.count(models.HitLog.id))
                .filter(
                    models.HitLog.project_id == project.id,
                    models.HitLog.created_at >= day_start,
                    models.HitLog.status == 204,
                )
                .scalar()
            ) or 0

            if sent_today >= project.daily_hits:
                continue  # дневной план уже выполнен

            target_by_now = project.daily_hits * elapsed_fraction
            deficit = target_by_now - sent_today
            if deficit <= 0:
                continue  # идём с опережением графика

            # Целую часть дефицита досылаем сразу, дробную — вероятностно,
            # чтобы в среднем темп сходился точно к daily_hits.
            hits_per_minute = math.floor(deficit)
            if random.random() < (deficit - hits_per_minute):
                hits_per_minute += 1

            # Потолок на минуту: не более 10x среднего темпа (мин. 5) —
            # чтобы после простоя не было резкого всплеска трафика.
            burst_cap = max(5, math.ceil(project.daily_hits / 1440 * 10))
            hits_per_minute = min(hits_per_minute, burst_cap)

            # Не превышаем дневной план
            hits_per_minute = min(hits_per_minute, project.daily_hits - sent_today)

            hits_to_send = min(hits_per_minute, user.credits)

            if hits_to_send <= 0:
                continue

            # Запускаем задачу для этого проекта
            send_project_hits.delay(
                project_id=project.id,
                user_id=user.id,
                hits_count=hits_to_send,
                tid=project.ga_tid,
                site_url=project.site_url,
                sources=project.sources,
                geo=project.geo,
                gtm_id=project.gtm_id,
                device=project.device or "desktop",
                pages_enabled=project.pages_enabled,
                pages=project.pages_map,
            )
    finally:
        db.close()


@celery.task
def send_project_hits(
    project_id: int,
    user_id: int,
    hits_count: int,
    tid: str,
    site_url: str,
    sources: dict,
    geo: dict,
    gtm_id: str = None,
    device: str = "desktop",
    pages_enabled: bool = False,
    pages: dict = None,
):
    """Отправляет hits_count хитов для одного проекта, списывает кредиты."""
    from app.database import SessionLocal
    from app import models
    from app.core.credits import reserve_credits, refund_credits

    if not sources or not geo:
        return

    db = SessionLocal()
    try:
        # Атомарно резервируем кредиты ДО отправки — защита от overspend
        # при параллельных воркерах. Неотправленные хиты вернём рефандом.
        reserved = reserve_credits(db, user_id, hits_count)
        if reserved <= 0:
            return
        hits_count = reserved

        # Генерируем задания
        from app.core.devices import normalize_device
        device_map = normalize_device(device)
        # Цільові сторінки — тільки якщо фіча увімкнена і список не порожній
        target_pages = pages if (pages_enabled and pages) else None

        jobs = []
        for _ in range(hits_count):
            country = pick_weighted(geo)
            source = pick_weighted(sources)
            page_path = pick_weighted(target_pages) if target_pages else None
            jobs.append((tid, site_url, country, source, None, gtm_id, pick_weighted(device_map), page_path))

        # Параллельная отправка
        ok_count = 0
        logs = []
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = {ex.submit(send_hit, *j): j for j in jobs}
            for f in as_completed(futures):
                result = f.result()
                if result["status"] == 204:
                    ok_count += 1
                    # Логируем только успешные хиты
                    logs.append(models.HitLog(
                        project_id=project_id,
                        country=result.get("country"),
                        source=result.get("source"),
                        medium=result.get("medium", "none"),
                        status=204,
                    ))

        # Записываем логи пачкой
        db.bulk_save_objects(logs)

        # Возвращаем кредиты за неудавшиеся хиты (зарезервировали больше, чем ушло)
        refund_credits(db, user_id, hits_count - ok_count)

        # Обновляем счётчик отправленного
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if project:
            project.hits_sent = (project.hits_sent or 0) + ok_count

        db.commit()
        log.info("Project %s: sent %d/%d hits", project_id, ok_count, hits_count)

    except Exception as e:
        db.rollback()
        log.error("send_project_hits error: %s", e)
    finally:
        db.close()
