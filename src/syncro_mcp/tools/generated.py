"""Registrar for spec-generated tools (see generated_ops.py).

Every generated tool (reads included) is shipped switched off: it carries
_meta.requiresExplicitGrant=true and is listed and run only for requests that ask for it
(explicit.py). Without a check_grant callable none is registered at all.
Write and high_risk tools additionally need confirm=true. Responses are trimmed.
"""
import inspect
import json
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.types import ToolAnnotations
from pydantic import Field

from . import explicit
from .generated_ops import OPS
from . import generated_ops as _gops

# optional vendor-wide extra parameter on every tool, e.g. {"name": "organization_id", "kwarg": "organization_id", "desc": "..."};
# passed to client.request(<kwarg>=value) when set.
EXTRA_PARAM = getattr(_gops, "EXTRA_PARAM", None)

# Classes that are registered at all. The header that opens gated tools can be set by any caller (explicit.py), so it is
# no protection for tools that change data or return secrets: those stay out until something stronger decides (T-725).
SERVED = ("read",)

MAX_CHARS = 24000
MAX_ITEMS = 50
MAX_STR = 600
_PY = {"string": str, "integer": int, "number": float, "boolean": bool, "object": dict[str, Any]}


def error_envelope(code: str, message: str, retryable: bool = False, status: int | None = None) -> str:
    err = {"code": code, "message": message[:400], "retryable": retryable}
    if status is not None:
        err["http_status"] = status
    return json.dumps({"error": err}, ensure_ascii=False)


def slim(o: Any, depth: int = 0) -> Any:
    """Drop empty values, cap long strings and lists so responses stay small."""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            v = slim(v, depth + 1)
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[k] = v
        return out
    if isinstance(o, list):
        items = [slim(v, depth + 1) for v in o[:MAX_ITEMS]]
        if len(o) > MAX_ITEMS:
            items.append({"_truncated": f"{len(o) - MAX_ITEMS} more items omitted"})
        return items
    if isinstance(o, str) and len(o) > MAX_STR:
        return o[:MAX_STR] + "…"
    return o


def render(data: Any) -> str:
    text = json.dumps(slim(data), ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_CHARS:
        text = json.dumps({"truncated": True, "partial": text[:MAX_CHARS]}, ensure_ascii=False)
    return text


def _ann(op):
    cls, m = op["cls"], op["method"]
    if cls in ("read", "restricted_read"):
        return ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)
    return ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=m in ("DELETE", "PUT", "PATCH") or cls == "high_risk",
        idempotentHint=m in ("PUT", "DELETE"),
        openWorldHint=True,
    )


def _ptype(p):
    t = p["type"]
    if t == "array":
        if p.get("enum"):
            return list[Literal[tuple(p["enum"])]]
        return list[_PY.get(p["item"] or "string", str)]
    if p.get("enum") and t == "string":
        return Literal[tuple(p["enum"])]
    if p.get("enum") and t == "integer":
        return Literal[tuple(p["enum"])]
    return _PY.get(t, str)


def _build_fn(op, client_factory, check_grant, guard=None):
    gated = True  # every generated tool is off by default (lead supplement 2026-12-22 11:45), reads included
    confirm_needed = op["cls"] in ("write", "high_risk")
    sig = []
    for p in op["params"]:
        desc = p["desc"] or p["wire"]
        if p.get("enum"):
            desc = f"{desc} (one of: {', '.join(map(str, p['enum']))})"
        ann = Annotated[_ptype(p), Field(description=f"[{p['loc']}] {desc}")]
        if p["req"]:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, annotation=ann))
        else:
            sig.append(inspect.Parameter(p["py"], inspect.Parameter.KEYWORD_ONLY, default=None, annotation=ann | None))
    if EXTRA_PARAM and EXTRA_PARAM["name"] not in {p["py"] for p in op["params"]}:
        sig.append(inspect.Parameter(
            EXTRA_PARAM["name"], inspect.Parameter.KEYWORD_ONLY, default=None,
            annotation=Annotated[str, Field(description=EXTRA_PARAM["desc"])] | None))
    b = op["body"]
    if b:
        bt = {"json": dict[str, Any] | list[Any], "form": dict[str, Any], "multipart": dict[str, Any], "text": str}[b["kind"]]
        ann = Annotated[bt, Field(description=b["desc"] or "Request body")]
        if b["req"]:
            sig.append(inspect.Parameter("body", inspect.Parameter.KEYWORD_ONLY, annotation=ann))
        else:
            sig.append(inspect.Parameter("body", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=ann | None))
    if confirm_needed:
        sig.append(inspect.Parameter(
            "confirm", inspect.Parameter.KEYWORD_ONLY, default=False,
            annotation=Annotated[bool, Field(description="Must be true to execute this change")]))
    sig.sort(key=lambda x: x.default is not inspect.Parameter.empty)

    async def fn(**kw):
        if gated and (check_grant is None or check_grant(op["name"]) is not True):
            return error_envelope("unauthorized", "Explicit grant required")
        if confirm_needed and kw.pop("confirm", False) is not True:
            return error_envelope("invalid_argument", "Explicit confirmation required (confirm=true)")
        client = client_factory()
        if client is None:
            return error_envelope("not_configured", "No credentials configured for this vendor.")
        if guard is not None:  # vendor guardrails (allow-lists, protected targets) run BEFORE any vendor call
            denial = await guard(op, dict(kw), client)
            if denial is not None:
                return denial
        path, query, hdrs = op["path"], {}, {}
        for p in op["params"]:
            v = kw.get(p["py"])
            if v is None or p.get("local"):  # local params steer the client/guard and are never sent on the wire
                continue
            if p["loc"] == "path":
                s = str(v)
                if s in ("", ".", "..") or ("/" in s and not p.get("slash")) or (p.get("slash") and ".." in s.split("/")):
                    return error_envelope("invalid_argument", f"Invalid value for {p['wire']}")
                path = path.replace("{" + p["wire"] + "}", quote(s, safe="/" if p.get("slash") else ""))
            elif p["loc"] == "header":
                hdrs[p["wire"]] = str(v)
            else:
                if isinstance(v, bool):
                    v = "true" if v else "false"
                elif isinstance(v, list) and p.get("csv"):
                    v = ",".join(str(x) for x in v)
                query[p["wire"]] = v
        body = kw.get("body")
        kwargs: dict[str, Any] = {"params": query or None}
        if hdrs:
            kwargs["headers"] = hdrs
        if EXTRA_PARAM and kw.get(EXTRA_PARAM["name"]) is not None and EXTRA_PARAM["name"] not in {p["py"] for p in op["params"]}:
            kwargs[EXTRA_PARAM["kwarg"]] = kw[EXTRA_PARAM["name"]]
        if guard is not None and op.get("g"):
            kwargs["op"] = op
            kwargs["args"] = dict(kw)
        if b and body is not None:
            if b["kind"] == "json":
                kwargs["json_body"] = body
            elif b["kind"] == "form":
                kwargs["form_body"] = body
            elif b["kind"] == "multipart":
                kwargs["multipart_body"] = body
            else:
                kwargs.update(content=body, content_type=b["ct"])
        try:
            data = await client.request(op["method"], path, **kwargs)
        except httpx.HTTPError:
            return error_envelope("upstream_error", "Network error calling the vendor API.", True)
        except Exception as exc:  # vendor client errors carry status_code
            st = getattr(exc, "status_code", None)
            if st is None:
                raise
            code = {400: "invalid_argument", 401: "unauthorized", 403: "unauthorized", 404: "not_found",
                    409: "conflict", 422: "invalid_argument", 429: "rate_limited"}.get(st, "upstream_error")
            if getattr(exc, "_code", None) and callable(getattr(exc, "to_envelope", None)):
                return exc.to_envelope()  # vendor error with an explicit, actionable code (e.g. delegation not configured)
            msg = str(exc)
            if op["method"] != "GET":
                msg = "Could not confirm the change. Verify before retrying."
            return error_envelope(code, msg, op["method"] == "GET" and (st == 429 or st >= 500), st)
        if data is None:
            return json.dumps({"ok": True})
        return render(data)

    fn.__signature__ = inspect.Signature(sig, return_annotation=str)
    fn.__name__ = op["name"]
    fn.__doc__ = op["summary"] or op["name"]
    return fn


def register(mcp, client_factory, *, check_grant=None, existing=(), guard=None, served=SERVED):
    for op in OPS:
        if op["name"] in existing:
            continue
        if op["cls"] not in served:
            continue
        if check_grant is None:
            continue  # all generated tools (reads too) are only registered behind the grant gate
        if op.get("g") and guard is None:
            continue  # guarded ops are never exposed without their guardrail hook (fail closed)
        gated = True
        meta = {"category": "generated", "tags": ["generated", op["cls"]], "requiresExplicitGrant": gated}
        note = {"read": "", "restricted_read": " [sensitive data]", "write": " [write: needs confirm=true]",
                "high_risk": " [high risk: needs confirm=true]"}[op["cls"]]
        mcp.add_tool(
            _build_fn(op, client_factory, check_grant, guard),
            name=op["name"],
            description=(op["summary"] or op["name"]) + f" ({op['method']} {op['path']})" + note,
            annotations=_ann(op),
            meta=meta,
        )
    if check_grant is not None:
        explicit.install(mcp, [op["name"] for op in OPS if op["name"] not in existing and op["cls"] in served])
