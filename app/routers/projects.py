import json
import math
import re
import requests as http_requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from fastapi import APIRouter, Depends, Request, Form, HTTPException, BackgroundTasks
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse
from sqlalchemy.orm import Session
from app.database import get_db
from app import models
from app.auth import get_current_user
from app.core.gcollect import send_hit, pick_weighted
from app.core.pages import normalize_pages

router = APIRouter()
from app.core.templating import templates

SOURCE_LABELS = {
    "google_organic": "Google Organic", "bing_organic": "Bing Organic",
    "duckduckgo_organic": "DuckDuckGo", "yahoo_organic": "Yahoo",
    "youtube_organic": "YouTube", "google_cpc": "Google Ads",
    "instagram": "Instagram", "facebook": "Facebook",
    "linkedin": "LinkedIn", "twitter": "Twitter / X",
    "pinterest": "Pinterest", "tiktok": "TikTok",
    "chatgpt": "ChatGPT", "perplexity": "Perplexity AI",
    "gemini": "Gemini", "copilot": "Copilot", "grok": "Grok",
    "whatsapp": "WhatsApp", "telegram": "Telegram",
    "email": "Email", "direct": "Direct", "referral": "Referral",
    # legacy keys
    "organic": "Google Organic", "social": "Social", "cpc": "Google Ads",
}

COUNTRIES = [
    ("UA", "Ukraine"), ("DE", "Germany"), ("PL", "Poland"), ("FR", "France"),
    ("IT", "Italy"), ("ES", "Spain"), ("CZ", "Czech Republic"), ("SK", "Slovakia"),
    ("HU", "Hungary"), ("RO", "Romania"), ("GB", "United Kingdom"), ("NL", "Netherlands"),
    ("BE", "Belgium"), ("AT", "Austria"), ("CH", "Switzerland"), ("SE", "Sweden"),
    ("NO", "Norway"), ("DK", "Denmark"), ("FI", "Finland"), ("PT", "Portugal"),
    ("GR", "Greece"), ("BG", "Bulgaria"), ("HR", "Croatia"), ("RS", "Serbia"),
    ("TR", "Turkey"), ("US", "United States"),
]


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    projects = db.query(models.Project).filter(models.Project.user_id == user.id).all()
    return templates.TemplateResponse("dashboard.html", {
        "request": request, "user": user, "projects": projects,
    })


@router.get("/api/dashboard/sparklines", response_class=JSONResponse)
def dashboard_sparklines(
    minutes: int = 30,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """
    Кліки по хвилинах одразу для всіх проєктів користувача —
    для міні-графіків у списку на головній. Один запит замість N.
    """
    from datetime import datetime, timedelta

    minutes = max(5, min(minutes, 180))
    now = datetime.utcnow().replace(second=0, microsecond=0)
    since = now - timedelta(minutes=minutes - 1)

    project_ids = [
        pid for (pid,) in db.query(models.Project.id)
        .filter(models.Project.user_id == user.id).all()
    ]
    if not project_ids:
        return JSONResponse({"minutes": minutes, "projects": {}})

    rows = (
        db.query(models.HitLog.project_id, models.HitLog.created_at)
        .filter(
            models.HitLog.project_id.in_(project_ids),
            models.HitLog.created_at >= since,
            models.HitLog.status == 204,
        )
        .all()
    )

    buckets = {pid: [0] * minutes for pid in project_ids}
    for pid, created in rows:
        if created is None:
            continue
        if created.tzinfo is not None:
            created = created.replace(tzinfo=None)
        idx = int((created.replace(second=0, microsecond=0) - since).total_seconds() // 60)
        if 0 <= idx < minutes:
            buckets[pid][idx] += 1

    return JSONResponse({
        "minutes": minutes,
        "projects": {
            str(pid): {
                "points": vals,
                "total": sum(vals),
                # останню хвилину не беремо — вона ще не завершилась
                "current": vals[-2] if len(vals) > 1 else 0,
                "peak": max(vals),
            }
            for pid, vals in buckets.items()
        },
    })


@router.get("/api/detect-ga", response_class=JSONResponse)
def detect_ga(url: str, user: models.User = Depends(get_current_user)):
    """
    Extracts the GA4 Measurement ID (G-XXXX) from a site.

    The G- ID is almost never in the page HTML directly — modern sites
    load it through a tag loader (Google Tag GT-XXXX, GA4 gtag G-XXXX,
    or a GTM container GTM-XXXX). So:
      1. scan the HTML for any googletagmanager loader id (G-/GT-/AW-/GTM-);
      2. fetch each loader script from googletagmanager.com and pull the
         real G-XXXX destination id(s) out of it.
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0.0.0 Safari/537.36"
    }
    try:
        if not url.startswith("http"):
            url = "https://" + url
        html = http_requests.get(url, timeout=10, headers=headers).text

        ga4_ids = set(re.findall(r'G-[A-Z0-9]{6,}', html))
        gtm_ids = set(re.findall(r'GTM-[A-Z0-9]{4,}', html))

        # Tag loaders referenced in the HTML (gtag/js or gtm.js)
        loader_ids = set(re.findall(r'(?:gtag/js|gtm\.js)\?id=([A-Z]{1,3}-[A-Z0-9]+)', html))
        loader_ids |= gtm_ids

        # Fetch each loader and pull the real G- destination id(s) out
        for tag_id in loader_ids:
            loader = "gtm.js" if tag_id.startswith("GTM-") else "gtag/js"
            try:
                script = http_requests.get(
                    f"https://www.googletagmanager.com/{loader}?id={tag_id}",
                    timeout=10, headers=headers,
                ).text
                ga4_ids.update(re.findall(r'G-[A-Z0-9]{6,}', script))
            except Exception:
                pass  # loader fetch failed — keep whatever we already have

        ga4_ids = sorted(ga4_ids)
        gtm_ids = sorted(gtm_ids)
        return {
            "ok": True,
            "ga4_id": ga4_ids[0] if ga4_ids else None,
            "gtm_id": gtm_ids[0] if gtm_ids else None,
            "all_ga4": ga4_ids,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/projects/create", response_class=HTMLResponse)
def create_project_page(request: Request, user: models.User = Depends(get_current_user)):
    return templates.TemplateResponse("project_create.html", {
        "request": request, "user": user, "countries": COUNTRIES,
    })


@router.post("/projects/create")
def create_project(
    request: Request,
    name: str = Form(...),
    site_url: str = Form(...),
    ga_tid: str = Form(...),
    gtm_id: str = Form(""),
    daily_hits: int = Form(100),
    device_desktop: int = Form(100),
    device_mobile: int = Form(0),
    device_tablet: int = Form(0),
    source_keys: list = Form(...),
    source_percents: list = Form(...),
    geo_countries: list = Form(...),
    geo_percents: list = Form(...),
    pages_enabled: str = Form(""),
    page_paths: list = Form([]),
    page_percents: list = Form([]),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    sources = {k: int(p) for k, p in zip(source_keys, source_percents) if int(p) > 0}
    geo = {c: int(p) for c, p in zip(geo_countries, geo_percents) if int(p) > 0}
    device = {k: v for k, v in [("desktop", device_desktop), ("mobile", device_mobile), ("tablet", device_tablet)] if v > 0}
    pages = normalize_pages({p: w for p, w in zip(page_paths, page_percents)})
    # Fallbacks — empty dicts would later crash pick_weighted()
    if not device:
        device = {"desktop": 100}
    if not sources:
        sources = {"google_organic": 100}
    if not geo:
        geo = {"UA": 100}

    project = models.Project(
        user_id=user.id,
        name=name,
        site_url=site_url,
        ga_tid=ga_tid,
        gtm_id=gtm_id or None,
        daily_hits=daily_hits,
        device=device,
        sources=sources,
        geo=geo,
        pages_enabled=pages_enabled in ("on", "true", "1"),
        pages=pages,
        status="paused",
    )
    db.add(project)
    db.commit()
    return RedirectResponse(f"/projects/{project.id}", status_code=302)


@router.get("/projects/{project_id}", response_class=HTMLResponse)
def project_detail(
    project_id: int, request: Request,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == user.id,
    ).first()
    if not project:
        raise HTTPException(404)

    # Статистика за последние 24ч — только успешные хиты (status=204)
    from sqlalchemy import func
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(hours=24)
    base = db.query(models.HitLog).filter(
        models.HitLog.project_id == project_id,
        models.HitLog.created_at >= since,
        models.HitLog.status == 204,
    )
    stats_country = (
        base.with_entities(models.HitLog.country, func.count(models.HitLog.id))
        .group_by(models.HitLog.country).all()
    )
    stats_source = (
        base.with_entities(models.HitLog.source, func.count(models.HitLog.id))
        .filter(models.HitLog.source.isnot(None), models.HitLog.source != "")
        .group_by(models.HitLog.source)
        .order_by(func.count(models.HitLog.id).desc())
        .all()
    )

    # Map source keys to readable labels
    stats_source_labeled = [
        (SOURCE_LABELS.get(src, src), count)
        for src, count in stats_source
    ]

    return templates.TemplateResponse("project_detail.html", {
        "request": request, "user": user, "project": project,
        "countries": COUNTRIES,
        "stats_country": stats_country,
        "stats_source": stats_source_labeled,
    })


@router.get("/projects/{project_id}/api/timeline", response_class=JSONResponse)
def project_timeline(
    project_id: int,
    minutes: int = 60,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Кліки по хвилинах за останні `minutes` — для живого графіка."""
    from datetime import datetime, timedelta
    from app.core.timeutil import to_local

    project = db.query(models.Project).filter(
        models.Project.id == project_id,
        models.Project.user_id == user.id,
    ).first()
    if not project:
        raise HTTPException(404)

    minutes = max(5, min(minutes, 1440))
    now = datetime.utcnow().replace(second=0, microsecond=0)
    since = now - timedelta(minutes=minutes - 1)

    rows = (
        db.query(models.HitLog.created_at)
        .filter(
            models.HitLog.project_id == project_id,
            models.HitLog.created_at >= since,
            models.HitLog.status == 204,
        )
        .all()
    )

    # Розкладаємо по хвилинних кошиках у Python — не залежимо від
    # date_trunc/strftime, які відрізняються в SQLite та PostgreSQL.
    buckets = {}
    for (created,) in rows:
        if created is None:
            continue
        if created.tzinfo is not None:
            created = created.replace(tzinfo=None)
        key = int((created.replace(second=0, microsecond=0) - since).total_seconds() // 60)
        if 0 <= key < minutes:
            buckets[key] = buckets.get(key, 0) + 1

    points = [
        {
            # since/now у коді — UTC (utcnow); на графіку показуємо київський час
            "t": to_local(since + timedelta(minutes=i)).strftime("%H:%M"),
            "v": buckets.get(i, 0),
        }
        for i in range(minutes)
    ]
    total = sum(b["v"] for b in points)
    return JSONResponse({
        "points": points,
        "total": total,
        "current": points[-1]["v"] if points else 0,
        "peak": max((b["v"] for b in points), default=0),
    })


@router.post("/projects/{project_id}/toggle")
def toggle_project(
    project_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    project = db.query(models.Project).filter(
        models.Project.id == project_id, models.Project.user_id == user.id
    ).first()
    if not project:
        raise HTTPException(404)
    if project.status == "active":
        project.status = "paused"
    else:
        if user.credits <= 0:
            raise HTTPException(400, "Недостаточно кредитов")
        project.status = "active"
    db.commit()
    return RedirectResponse(f"/projects/{project_id}", status_code=302)


@router.post("/projects/{project_id}/update")
def update_project(
    project_id: int,
    request: Request,
    name: str = Form(...),
    daily_hits: int = Form(100),
    device_desktop: int = Form(0),
    device_mobile: int = Form(0),
    device_tablet: int = Form(0),
    source_keys: list = Form(...),
    source_percents: list = Form(...),
    geo_countries: list = Form(...),
    geo_percents: list = Form(...),
    pages_enabled: str = Form(""),
    page_paths: list = Form([]),
    page_percents: list = Form([]),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    project = db.query(models.Project).filter(
        models.Project.id == project_id, models.Project.user_id == user.id
    ).first()
    if not project:
        raise HTTPException(404)

    device = {k: v for k, v in [("desktop", device_desktop), ("mobile", device_mobile), ("tablet", device_tablet)] if v > 0}
    sources = {k: int(p) for k, p in zip(source_keys, source_percents) if int(p) > 0}
    geo = {c: int(p) for c, p in zip(geo_countries, geo_percents) if int(p) > 0}
    pages = normalize_pages({p: w for p, w in zip(page_paths, page_percents)})
    # Fallbacks — empty dicts would later crash pick_weighted()
    if not device:
        device = {"desktop": 100}
    if not sources:
        sources = {"google_organic": 100}
    if not geo:
        geo = {"UA": 100}

    from sqlalchemy.orm.attributes import flag_modified
    project.name = name
    project.daily_hits = daily_hits
    project.device = device
    project.sources = sources
    project.geo = geo
    project.pages_enabled = pages_enabled in ("on", "true", "1")
    project.pages = pages
    flag_modified(project, "device")
    flag_modified(project, "sources")
    flag_modified(project, "geo")
    flag_modified(project, "pages")
    db.commit()
    return RedirectResponse(f"/projects/{project_id}", status_code=302)


def _send_hits_sync(project_id: int, user_id: int, count: int, tid: str, site_url: str, sources: dict, geo: dict, gtm_id: str, device=None, pages_enabled: bool = False, pages: dict = None):
    """Синхронная отправка хитов — используется для немедленного запуска."""
    from app.database import SessionLocal
    from app.core.credits import reserve_credits, refund_credits
    if not sources or not geo:
        return
    db = SessionLocal()
    try:
        # Атомарно резервируем кредиты до отправки (защита от overspend)
        reserved = reserve_credits(db, user_id, count)
        if reserved <= 0:
            return
        count = reserved

        from app.core.devices import normalize_device
        device_map = normalize_device(device)
        # Цільові сторінки — тільки якщо фіча увімкнена і список не порожній,
        # інакше кожен хіт іде на site_url без підміни шляху
        target_pages = pages if (pages_enabled and pages) else None

        jobs = [
            (
                tid, site_url, pick_weighted(geo), pick_weighted(sources), None, gtm_id,
                pick_weighted(device_map), pick_weighted(target_pages) if target_pages else None,
            )
            for _ in range(count)
        ]
        ok = 0
        logs = []
        with ThreadPoolExecutor(max_workers=10) as ex:
            futures = {ex.submit(send_hit, *j): j for j in jobs}
            for f in as_completed(futures):
                r = f.result()
                if r["status"] == 204:
                    ok += 1
                    logs.append(models.HitLog(
                        project_id=project_id, country=r.get("country"),
                        source=r.get("source"), medium=r.get("medium", "none"), status=204,
                    ))
        db.bulk_save_objects(logs)
        # Возвращаем кредиты за неотправленные хиты
        refund_credits(db, user_id, count - ok)
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if project: project.hits_sent = (project.hits_sent or 0) + ok
        db.commit()
    finally:
        db.close()


@router.post("/projects/{project_id}/send-now")
def send_now(
    project_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    project = db.query(models.Project).filter(
        models.Project.id == project_id, models.Project.user_id == user.id
    ).first()
    if not project:
        raise HTTPException(404)
    if user.credits <= 0:
        raise HTTPException(400, "Недостаточно кредитов")
    if not project.sources or not project.geo:
        raise HTTPException(400, "Настройте источники трафика и гео-таргетинг")

    # Порция за 1 минуту
    count = min(max(1, math.ceil(project.daily_hits / 1440)), user.credits, 50)

    background_tasks.add_task(
        _send_hits_sync,
        project_id=project.id, user_id=user.id, count=count,
        tid=project.ga_tid, site_url=project.site_url,
        sources=project.sources, geo=project.geo, gtm_id=project.gtm_id,
        device=project.device,
        pages_enabled=project.pages_enabled, pages=project.pages_map,
    )
    return JSONResponse({"ok": True, "count": count})


@router.post("/projects/{project_id}/delete")
def delete_project(
    project_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    project = db.query(models.Project).filter(
        models.Project.id == project_id, models.Project.user_id == user.id
    ).first()
    if not project:
        raise HTTPException(404)
    # hit_logs are removed via ORM cascade (Project.hit_logs delete-orphan)
    db.delete(project)
    db.commit()
    return RedirectResponse("/dashboard", status_code=302)
