"""
Конвертація часу для показу користувачу.

Внутрішньо все зберігається і рахується в UTC (celery beat, HitLog.created_at,
денні квоти в tasks.py) — це не змінюємо. Тут лише переводимо готовий UTC
час у київський, коли він іде НА ЕКРАН (графік, дати в таблицях).
"""

from datetime import timezone
from zoneinfo import ZoneInfo

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def to_local(dt):
    """UTC (наївний або aware) -> aware datetime у Europe/Kyiv."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KYIV_TZ)
