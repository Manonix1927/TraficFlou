"""
Спільний Jinja2Templates: у кожен шаблон автоматично потрапляють
t() (переклад), lang (поточна мова) і languages (перемикач).
"""

from fastapi.templating import Jinja2Templates
from app.core.i18n import LANGUAGES, make_translator, resolve_lang
from app.core.timeutil import to_local


def _i18n_context(request) -> dict:
    lang = resolve_lang(request)
    return {
        "lang": lang,
        "t": make_translator(lang),
        "languages": LANGUAGES,
    }


templates = Jinja2Templates(
    directory="app/templates",
    context_processors=[_i18n_context],
)
# {{ some_utc_datetime | localtime }} — переводить UTC у Europe/Kyiv для показу
templates.env.filters["localtime"] = to_local
