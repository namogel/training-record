from __future__ import annotations

import datetime as dt

from django import template
from django.utils.html import format_html

register = template.Library()


@register.filter
def hms(value: dt.timedelta | None) -> str:
    """Timedelta as h:mm:ss, dropping the hour when there isn't one."""
    if not isinstance(value, dt.timedelta):
        return ""
    hours, remainder = divmod(int(value.total_seconds()), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


@register.filter
def km(value: float | None) -> str:
    return f"{value / 1000:.2f}" if value else "—"


@register.filter
def metres(value: float | None) -> str:
    return f"{value:.0f}" if value else "—"


@register.filter
def speed(value: float | None) -> str:
    return f"{value:.1f}" if value else "—"


@register.filter
def pace(value: float | None) -> str:
    """Speed in km/h shown as minutes per kilometre, e.g. 11.81 -> "5:04"."""
    if not value or value <= 0:
        return "—"
    seconds = round(3600 / value)
    return f"{seconds // 60}:{seconds % 60:02d}"


@register.simple_tag(takes_context=True)
def sort_header(context, key: str, label: str, numeric: bool = False) -> str:
    """A column header that cycles the list order: ascending, descending, none."""
    current = context["request"].GET.get("order", "")
    if current == key:
        state, arrow = "ascending", "▲"
    elif current == f"-{key}":
        state, arrow = "descending", "▼"
    else:
        state, arrow = "none", ""
    return format_html(
        '<th class="{}" aria-sort="{}"><button type="button" class="sort" data-sort="{}">'
        '{}<span class="sort-arrow">{}</span></button></th>',
        "num" if numeric else "",
        state,
        key,
        label,
        arrow,
    )
