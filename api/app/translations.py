"""Translation coverage for localized fields.

A localized field is missing in a locale when another locale holds a value for it
and that locale holds nothing or an empty string. The report reads working drafts
in one content type, applies the reader's field rules, and does not change content.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from .content import get_type
from .models import Entry, Project
from .permissions import field_visible, redact, rule_paths
from .schema import LOCALE
from .security import CmsError, require

MAX_REPORTED = 100
BATCH = 500


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _missing_in_map(value: Any, locale: str) -> bool:
    if not isinstance(value, dict):
        return False
    if not _empty(value.get(locale)):
        return False
    return any(not _empty(other) for key, other in value.items() if key != locale)


def missing_paths(fields: list[dict], data: Any, locale: str, prefix: str = "") -> list[str]:
    """Paths of localized values that other locales have and `locale` lacks."""
    if not isinstance(data, dict):
        return []
    found: list[str] = []
    for field in fields:
        name = field["name"]
        path = f"{prefix}.{name}" if prefix else name
        found.extend(_missing_value(field, data.get(name), locale, path))
    return found


def _missing_value(field: dict, value: Any, locale: str, path: str) -> list[str]:
    if value is None:
        return []
    if field.get("localized"):
        return [path] if _missing_in_map(value, locale) else []
    kind = field.get("type")
    if kind == "object":
        return missing_paths(field.get("fields") or [], value, locale, path)
    if kind == "list" and isinstance(value, list):
        item = field.get("item") or {}
        found: list[str] = []
        for index, element in enumerate(value):
            found.extend(_missing_value(item, element, locale, f"{path}[{index}]"))
        return found
    return []


def has_localized(fields: list[dict]) -> bool:
    for field in fields:
        if field.get("localized"):
            return True
        if field.get("type") == "object" and has_localized(field.get("fields") or []):
            return True
        if field.get("type") == "list" and has_localized([{"name": "item", **(field.get("item") or {})}]):
            return True
    return False


def translation_coverage(session, identity, type_key: str, locale: str, first: int = 50) -> dict[str, Any]:
    """Entries of one type whose working draft lacks translations in `locale`."""
    require(identity)
    if identity.get("delivery") or identity.get("drafts"):
        raise CmsError("Translation coverage is editorial only.", "FORBIDDEN")
    if isinstance(first, bool) or not isinstance(first, int) or not 1 <= first <= MAX_REPORTED:
        raise CmsError(f"Use a page size of 1–{MAX_REPORTED}.")
    if not isinstance(locale, str) or not LOCALE.fullmatch(locale):
        raise CmsError("Use a valid locale code.")
    project = session.get(Project, identity["project_id"])
    if project is None:
        raise CmsError("Workspace not found.", "NOT_FOUND")
    if locale not in (project.locales or []):
        raise CmsError("Add this locale to the workspace before checking its translations.")
    definition = get_type(session, identity, type_key)
    fields = definition.fields or []
    report: dict[str, Any] = {
        "typeKey": definition.key,
        "locale": locale,
        "defaultLocale": project.default_locale,
        "localizedFields": has_localized(fields),
        "checked": 0,
        "incomplete": 0,
        "entries": [],
    }
    if not report["localizedFields"]:
        return report
    allowed = rule_paths(identity, definition.key, "read")
    show_title = field_visible(identity, definition, "title")
    query = (
        select(Entry)
        .where(
            Entry.project_id == identity["project_id"],
            Entry.type_id == definition.id,
            Entry.status != "deleted",
        )
        .order_by(Entry.updated_at.desc(), Entry.id)
        .execution_options(yield_per=BATCH)
    )
    for record in session.scalars(query):
        report["checked"] += 1
        data = redact(record.data if isinstance(record.data, dict) else {}, fields, "", allowed)
        paths = missing_paths(fields, data, locale)
        if not paths:
            continue
        report["incomplete"] += 1
        if len(report["entries"]) < first:
            report["entries"].append(
                {
                    "id": record.id,
                    "slug": record.slug,
                    "title": record.title if show_title else record.slug,
                    "status": record.status,
                    "version": record.version,
                    "missing": paths,
                }
            )
    return report
