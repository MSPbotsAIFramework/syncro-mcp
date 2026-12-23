"""Checks run before a generated tool calls Syncro: sort orders may only name fields that are safe to order by.

Ordering by a withheld field (cost, a custom field) would tell the caller the values it may not see.
"""
import re

from . import generated as G

_DIRECTION = r"(?:\s+(?:ASC|DESC))?"
_SORT_FIELDS = {
    "syncro_get_customers": {"id", "firstname", "lastname", "business_name", "email", "city", "state", "zip", "created_at", "updated_at"},
    "syncro_get_customer_assets": {"id", "name", "asset_type_id", "asset_serial", "customer_id", "created_at", "updated_at"},
    "syncro_get_products": {"id", "name", "sku", "upc_code", "category_id", "quantity", "price_retail", "created_at", "updated_at"},
}


def sort_problem(name: str, value: str) -> str | None:
    allowed = _SORT_FIELDS.get(name)
    if allowed is None:
        return None
    parts = [x.strip() for x in str(value).split(",")]
    for part in parts:
        m = re.fullmatch(r"([A-Za-z_]+)" + _DIRECTION, part, re.IGNORECASE)
        if not m or m.group(1).lower() not in allowed:
            return f"sort may only use these fields, optionally followed by ASC or DESC: {', '.join(sorted(allowed))}."
    return None


async def guard(op: dict, kw: dict, client) -> str | None:
    sort = kw.get("sort")
    if sort is not None:
        problem = sort_problem(op["name"], sort)
        if problem:
            return G.error_envelope("invalid_argument", problem)
    return None
