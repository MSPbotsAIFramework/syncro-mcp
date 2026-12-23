"""Changing, restricted and withheld-field behaviour of the generated tools (offline: httpx.MockTransport, no network)."""
import base64
import inspect
import json

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from syncro_mcp.api_client import SyncroClient, SyncroCredentials
from syncro_mcp.tools import generated as G
from syncro_mcp.tools import generated_guard, generated_ops, generated_shape
from syncro_mcp.tools.generated_ops import EFFECTS, OPS, SECRET_TOOLS

BY = {o["name"]: o for o in OPS}
ALL = ("read", "restricted_read", "write", "high_risk")
WRITES = sorted(n for n, o in BY.items() if o["cls"] in ("write", "high_risk"))
CREATE = "syncro_post_customers"
DELETE = "syncro_delete_tickets_id"
EMAIL = "syncro_post_invoices_id_email"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


class Upstream:
    def __init__(self, respond):
        self.respond, self.requests = respond, []

    async def handler(self, request):
        self.requests.append(request)
        r = self.respond(request)
        if isinstance(r, Exception):
            raise r
        return r


def make(respond, served=ALL):
    up = Upstream(respond)
    http = httpx.AsyncClient(transport=httpx.MockTransport(up.handler))
    app = FastMCP("t")
    G.register(app, lambda: SyncroClient(SyncroCredentials("acme", "k"), http_client=http), check_grant=lambda n: True,
               guard=generated_guard.guard, shape=generated_shape.shape, served=served)
    return app, up


async def call(app, name, args):
    res = await app.call_tool(name, args)
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(getattr(c, "text", str(c)) for c in content)


def args_for(name, **extra):
    op = BY[name]
    a = {}
    for p in op["params"]:
        if p["req"]:
            a[p["py"]] = {"integer": 7, "string": "v1", "number": 1, "boolean": True}[p["type"]]
    if op["body"] and op["body"]["req"]:
        a["body"] = {"k": "v"}
    a.update(extra)
    return a


# --- registration ---------------------------------------------------------------------------------------------

def test_all_classes_are_served_behind_the_grant():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    app = FastMCP("t")
    G.register(app, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in app._tool_manager.list_tools()}
    assert names == {o["name"] for o in OPS if o["cls"] in G.SERVED}
    assert all(t.meta["requiresExplicitGrant"] is True for t in app._tool_manager.list_tools())


def test_counts_and_exclusions():
    from collections import Counter

    c = Counter(o["cls"] for o in OPS)
    assert c["write"] + c["high_risk"] > 100 and c["restricted_read"] > 20 and c["read"] > 40

    assert generated_ops.UNTESTED is True


def test_every_changing_tool_says_what_it_does_and_is_marked_untested():
    app, _ = make(lambda r: httpx.Response(200, json={"ok": 1}))
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    for name in WRITES:
        t = tools[name]
        assert EFFECTS[name] and len(EFFECTS[name]) > 30, name
        assert EFFECTS[name] in t.description, name
        assert "[not yet tested with a live account]" in t.description, name
        assert "confirm" not in t.parameters["properties"], name
        assert t.meta["requiresExplicitGrant"] is True
    for name, t in tools.items():
        assert "[not yet tested with a live account]" in t.description, name
    for name in WRITES:
        if BY[name]["method"] == "DELETE":
            assert any(w in EFFECTS[name] for w in ("not recoverable", "Permanently", "cannot be restored")), name


def test_every_operation_of_the_public_spec_has_a_place():
    # 195 operations in https://api-docs.syncromsp.com/swagger.json: 195 tools, two of them return a secret on purpose
    assert len(OPS) == 195
    assert any(o["path"] == "/purchase_orders/{id}/attachments" and o["body"]["kind"] == "multipart" for o in OPS)


# --- a change is sent once ------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408])
async def test_a_change_is_not_resent_after_a_5xx_and_is_reported_unknown(status):
    app, up = make(lambda r: httpx.Response(status, json={"error": "x"}))
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert len(up.requests) == 1
    assert out["error"]["retryable"] is False
    assert "may already have been carried out" in out["error"]["message"]
    assert out["error"]["http_status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("closed"), httpx.ReadError("r"), httpx.WriteTimeout("w")])
async def test_a_change_is_not_resent_after_a_timeout_or_a_dropped_connection(exc):
    app, up = make(lambda r: exc)
    out = json.loads(await call(app, DELETE, args_for(DELETE)))
    assert len(up.requests) == 1
    assert out["error"]["retryable"] is False
    assert "may already have been carried out" in out["error"]["message"]


@pytest.mark.asyncio
async def test_a_connect_failure_says_it_was_not_sent_and_is_still_not_retried_automatically():
    app, up = make(lambda r: httpx.ConnectError("no route"))
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert len(up.requests) == 1
    assert out["error"]["retryable"] is False
    assert "was not sent" in out["error"]["message"]


@pytest.mark.asyncio
async def test_a_429_on_a_change_means_not_carried_out_and_may_be_sent_again_by_the_caller():
    app, up = make(lambda r: httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "slow down"}))
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert len(up.requests) == 1  # not re-sent by the server
    assert out["error"]["retryable"] is True and out["error"]["http_status"] == 429
    assert "Not carried out" in out["error"]["message"] and "send it again" in out["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_is_not_followed_and_not_taken_as_success(status):
    app, up = make(lambda r: httpx.Response(status, headers={"Location": "https://evil.example/x"}))
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert len(up.requests) == 1
    assert out["error"]["retryable"] is False and "may already have been carried out" in out["error"]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    httpx.Response(200, content=b""), httpx.Response(200, content=b"<html>login</html>"), httpx.Response(201, content=b"  ")])
async def test_an_empty_or_non_json_answer_to_a_change_is_result_unknown(response):
    app, up = make(lambda r: response)
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert out["error"]["retryable"] is False and "may already have been carried out" in out["error"]["message"]


@pytest.mark.asyncio
async def test_a_204_is_a_confirmation():
    app, _ = make(lambda r: httpx.Response(204))
    assert json.loads(await call(app, DELETE, args_for(DELETE))) == {"ok": True, "http_status": 204}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,reason", [(400, "bad"), (403, "no"), (404, "no such ticket"), (422, "Name can't be blank")])
async def test_a_refused_change_gives_the_real_reason_and_is_not_retryable(status, reason):
    app, up = make(lambda r: httpx.Response(status, json={"message": reason}))
    out = json.loads(await call(app, CREATE, args_for(CREATE)))
    assert len(up.requests) == 1
    assert reason in out["error"]["message"] and "Result unknown" not in out["error"]["message"]
    assert out["error"]["retryable"] is False and out["error"]["http_status"] == status


@pytest.mark.asyncio
async def test_reads_still_retry_a_429_and_a_5xx():
    seq = iter([httpx.Response(429, json={}), httpx.Response(503, json={}), httpx.Response(200, json={"customers": []})])
    app, up = make(lambda r: next(seq))
    out = await call(app, "syncro_get_products", {})
    assert len(up.requests) == 3 and "error" not in out


@pytest.mark.asyncio
async def test_a_read_does_not_follow_a_redirect():
    app, up = make(lambda r: httpx.Response(302, headers={"Location": "https://evil.example/x"}))
    out = json.loads(await call(app, "syncro_get_products", {}))
    assert len(up.requests) == 1 and out["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_a_change_goes_out_with_the_right_method_path_body_and_no_confirm():
    app, up = make(lambda r: httpx.Response(201, json={"customer": {"id": 5}}))
    out = json.loads(await call(app, CREATE, {"body": {"business_name": "Acme"}}))
    r = up.requests[0]
    assert (r.method, r.url.path) == ("POST", "/api/v1/customers")
    assert json.loads(r.content) == {"business_name": "Acme"}
    assert r.headers["authorization"] == "Bearer k" and out == {"customer": {"id": 5}}


# --- upload --------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_upload_sends_a_multipart_file_once():
    name = "syncro_post_purchase_orders_id_attachments"
    app, up = make(lambda r: httpx.Response(201, json={"attachment": {"id": 3}}))
    body = {"file": {"filename": "po.pdf", "content_base64": base64.b64encode(b"%PDF-1.4 x").decode(), "content_type": "application/pdf"},
            "name": "Quote"}
    out = json.loads(await call(app, name, {"id": 4, "body": body}))
    r = up.requests[0]
    assert r.url.path == "/api/v1/purchase_orders/4/attachments" and r.headers["content-type"].startswith("multipart/form-data")
    assert b'name="file"; filename="po.pdf"' in r.content and b"%PDF-1.4 x" in r.content and b'name="name"' in r.content
    assert out == {"attachment": {"id": 3}}


@pytest.mark.asyncio
async def test_upload_failure_is_unknown_and_not_resent():
    name = "syncro_post_purchase_orders_id_attachments"
    app, up = make(lambda r: httpx.ReadTimeout("t"))
    out = json.loads(await call(app, name, {"id": 4, "body": {"file": {"filename": "a.pdf", "text": "x"}}}))
    assert len(up.requests) == 1 and "may already have been carried out" in out["error"]["message"]


# --- withheld fields -----------------------------------------------------------------------------------------

SECRETS = {
    "id": 1, "name": "Cable", "price_cost": 3.5, "price_retail": 9, "cost_cents": 350, "hardwarecost": 4,
    "password": "hunter2", "registration_token_gcm": "tok", "credit_card_number": "4111", "account_number": "123",
    "recovery_keys": [{"id": "k", "key": "kk"}], "signature_data": "sig",
    "properties": {"Admin Password": "p@ss", "BitLocker Key": "x", "wifi psk": "y", "Location": "Room 4"},
    "custom_fields": [{"name": "Root password", "value": "r00t"}, {"name": "Floor", "value": "3"}],
    "line_items": [{"id": 2, "cost": 1, "price": 5}],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["syncro_get_products_id", "syncro_get_invoices_id", "syncro_get_customer_assets_id", "syncro_get_users_id",
                                  "syncro_post_products", "syncro_put_products_id", "syncro_get_wiki_pages_id"])
async def test_withheld_fields_never_come_back(name):
    app, _ = make(lambda r: httpx.Response(200, json={"thing": SECRETS}))
    out = await call(app, name, args_for(name))
    for leaked in ("hunter2", "3.5", "350", "tok", "4111", "p@ss", "r00t", "sig", "wifi", '"x"', '"kk"', "123"):
        assert leaked not in out, (name, leaked)
    assert "Cable" in out and "Room 4" in out and '"Floor"' in out  # ordinary content stays


@pytest.mark.parametrize("value,ok", [
    ("name ASC", True), ("name", True), ("name DESC, id ASC", True), ("price_retail DESC", True),
    ("price_cost ASC", False), ("cost_cents", False), ("properties", False), ("name; DROP", False), ("price_cost", False)])
def test_sort_may_only_use_safe_fields(value, ok):
    assert (generated_guard.sort_problem("syncro_get_products", value) is None) is ok


@pytest.mark.asyncio
async def test_sort_by_a_withheld_field_is_refused_before_any_call():
    app, up = make(lambda r: httpx.Response(200, json={"products": [{"id": 1}]}))
    out = json.loads(await call(app, "syncro_get_products", {"sort": "price_cost DESC"}))
    assert out["error"]["code"] == "invalid_argument" and not up.requests
    assert "products" in await call(app, "syncro_get_products", {"sort": "name ASC"})
    assert up.requests and up.requests[0].url.params["sort"] == "name ASC"


# --- paging --------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_answer_says_how_to_get_the_next_page():
    app, up = make(lambda r: httpx.Response(200, json={"products": [{"id": 1}], "meta": {"total_pages": 3, "page": 1}}))
    out = json.loads(await call(app, "syncro_get_products", {}))
    assert "page=2" in out["paging"] and "3" in out["paging"]
    app, up = make(lambda r: httpx.Response(200, json={"products": [{"id": 1}], "meta": {"total_pages": 3, "page": 3}}))
    assert "paging" not in json.loads(await call(app, "syncro_get_products", {"page": 3}))


@pytest.mark.asyncio
async def test_a_cut_page_says_how_to_see_the_rest():
    rows = [{"id": i} for i in range(80)]
    app, _ = make(lambda r: httpx.Response(200, json={"invoices": rows, "meta": {"total_pages": 1, "page": 1}}))
    out = json.loads(await call(app, "syncro_get_invoices", {}))
    assert "smaller per_page" in out["paging"] and out["invoices"][-1]["_truncated"]


# --- grant ---------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_without_the_grant_nothing_is_sent():
    up = Upstream(lambda r: httpx.Response(200, json={}))
    http = httpx.AsyncClient(transport=httpx.MockTransport(up.handler))
    app = FastMCP("t")
    G.register(app, lambda: SyncroClient(SyncroCredentials("acme", "k"), http_client=http), check_grant=lambda n: False, served=ALL)
    for name in (CREATE, DELETE, EMAIL):
        assert "unauthorized" in await call(app, name, args_for(name))
    assert not up.requests


def test_no_generated_tool_has_a_confirm_parameter():
    app, _ = make(lambda r: httpx.Response(200, json={}))
    for t in app._tool_manager.list_tools():
        assert "confirm" not in inspect.signature(t.fn).parameters


# --- tools that return a secret in plain text -----------------------------------------------------------------

KEY = "syncro_get_customer_assets_id_bitlocker_recovery_keys_re_de4877"
OTP = "syncro_post_otp_login"
PLAIN = {"recovery_password": "111111-222222-333333", "session_token": "tok-abc123", "password": "hunter2"}


def test_secret_tools_are_registered_and_say_so_first():
    assert set(SECRET_TOOLS) == {KEY, OTP}
    app, _ = make(lambda r: httpx.Response(200, json={}))
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    for n in SECRET_TOOLS:
        assert tools[n].description.startswith("Returns a password / secret in plain text."), n
        assert tools[n].meta["requiresExplicitGrant"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [KEY, OTP])
async def test_a_secret_tool_returns_the_secret_and_nothing_else_does(name):
    app, _ = make(lambda r: httpx.Response(200, json=PLAIN))
    out = json.loads(await call(app, name, args_for(name)))
    assert out["recovery_password"] == PLAIN["recovery_password"] and out["session_token"] == PLAIN["session_token"]
    other = "syncro_get_customers_id"
    out2 = await call(app, other, args_for(other))
    assert not any(v in out2 for v in PLAIN.values())


@pytest.mark.asyncio
async def test_a_secret_tool_error_does_not_echo_the_secret():
    app, _ = make(lambda r: httpx.Response(422, json={"message": "bad"}))
    out = await call(app, OTP, args_for(OTP, body={"code": "123456"}))
    assert "123456" not in out
