"""Paging text for generated Syncro list tools: how to fetch the next page, and what to do when a page is cut."""
import json
from typing import Any

from . import generated as G


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["method"] != "GET" or not isinstance(data, dict):
        return None
    has_page = any(p["py"] == "page" for p in op["params"])
    has_size = any(p["py"] == "per_page" for p in op["params"])
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    total = meta.get("total_pages")
    page = meta.get("page") if isinstance(meta.get("page"), int) else (kw.get("page") or 1)
    out = json.loads(G.render(data, frozenset(q['py'] for q in op['params'])))
    rows = [v for v in data.values() if isinstance(v, list)]
    cut = (out.get("truncated") is True and "partial" in out) or any(len(r) > G.MAX_ITEMS for r in rows)
    notes = []
    if cut and has_size:
        notes.append("This page was cut to fit. Repeat the same call with a smaller per_page (for example 25) to see every row.")
    elif cut and has_page:
        notes.append(f"This page was cut to fit. Narrow it with the filters; more rows may follow on page={page + 1 if isinstance(page, int) else 2}.")
    elif cut:
        notes.append("This page was cut to fit. Narrow it with the filters.")
    if has_page and isinstance(total, int) and isinstance(page, int) and page < total:
        notes.append(f"More pages exist (page {page} of {total}). For the next page repeat the same call with page={page + 1}.")
    if notes:
        out["paging"] = " ".join(notes)
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    return None
