"""Offline tests for spec-generated tools: one parametrized case per operation (in-process mock transport, no respx dependency).

Checks method, URL path, query params, request body, grant gating, _meta/annotations by class,
response trimming and the error envelope. No network, no credentials.
"""
import json
from urllib.parse import quote

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from syncro_mcp.tools import generated as G
from syncro_mcp.tools.generated_ops import OPS
from syncro_mcp.api_client import SyncroClient, SyncroCredentials

class _Calls(list):
    @property
    def last(self):
        return self[-1]


class _Route:
    def __init__(self, method, path):
        self.method, self.path, self.response, self.calls = method, path, None, _Calls()

    def mock(self, return_value):
        self.response = return_value
        return self

    @property
    def call_count(self):
        return len(self.calls)

    def matches(self, req):
        return (self.method is None or req.method == self.method) and (self.path is None or req.url.path == self.path)


class _MockTransport:
    """Patches httpx.AsyncClient.send so every client (including shared module-level ones) hits the routes."""

    def __init__(self, assert_all_called=True):
        self.routes, self.assert_all_called = [], assert_all_called

    def route(self, method=None, path=None):
        r = _Route(method, path)
        self.routes.append(r)
        return r

    def __enter__(self):
        mock = self

        async def send(client, request, **kw):
            await request.aread()
            for m_, p_, j_ in EXTRA:
                if request.method == m_ and request.url.path == p_:
                    return httpx.Response(200, json=j_, request=request)
            for r in mock.routes:
                if r.matches(request):
                    r.calls.append(type("Call", (), {"request": request}))
                    resp = r.response
                    return httpx.Response(resp.status_code, content=resp.content, headers=resp.headers, request=request)
            raise AssertionError(f"unmocked request {request.method} {request.url}")

        self._orig = httpx.AsyncClient.send
        httpx.AsyncClient.send = send
        return self

    def __exit__(self, *a):
        httpx.AsyncClient.send = self._orig
        if a[0] is None and self.assert_all_called:
            assert all(r.calls for r in self.routes), "a mocked route was not called"


class respx:  # minimal stand-in used below
    mock = staticmethod(lambda assert_all_called=True: _MockTransport(assert_all_called))


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """Vendor clients may back off and retry on 429/5xx; keep the offline tests instant."""
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


FACTORY = (lambda: SyncroClient(SyncroCredentials('acme','k')))
EXTRA = []  # auth/token calls a vendor client makes before each request
EXPECT = (lambda p: '/api/v1' + p)
BY = {o["name"]: o for o in OPS}


def _val(p):
    t = p["type"]
    if t == "array":
        if p.get("enum"):
            return [p["enum"][0]]
        return {"string": ["a", "b"], "integer": [1, 2], "number": [1.5], "boolean": [True]}.get(p["item"], [{"k": "v"}])
    if p.get("enum"):
        return p["enum"][0]
    return {"string": "v1", "integer": 7, "number": 1.5, "boolean": True, "object": {"k": "v"}}[t]


def _body(op):
    k = op["body"]["kind"]
    return "<x/>" if k == "text" else {"k": "v"}


def _args(op):
    a = {p["py"]: _val(p) for p in op["params"]}
    if op["body"]:
        a["body"] = _body(op)
    return a


_GRANT = {"fn": lambda n: True}
_APP = FastMCP("t")
G.register(_APP, FACTORY, check_grant=lambda n: _GRANT["fn"](n), served=("read", "restricted_read", "write", "high_risk"))


def _app(grant=lambda n: True):
    """One shared app (registering hundreds of tools is slow); the grant policy is swapped per test."""
    _GRANT["fn"] = grant if grant is not None else (lambda n: False)
    return _APP


def _text(res):
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(getattr(c, "text", str(c)) for c in content)


def _expected_path(op):
    path = op["path"]
    for p in op["params"]:
        if p["loc"] == "path":
            path = path.replace("{" + p["wire"] + "}", quote(str(_val(p)), safe="/" if p.get("slash") else ""))
    return EXPECT(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_tool(name):
    op = BY[name]
    app = _app()
    with respx.mock(assert_all_called=True) as mock:
        route = mock.route(method=op["method"], path=_expected_path(op)).mock(
            return_value=httpx.Response(200, json={"a": [1], "b": None, "c": "", "d": {}}))
        out = _text(await app.call_tool(name, _args(op)))
        req = route.calls.last.request
    assert req.method == op["method"]
    assert req.url.path == _expected_path(op)
    for p in op["params"]:
        if p["loc"] == "header":
            assert req.headers[p["wire"]] == str(_val(p)), p["wire"]
            continue
        if p["loc"] != "query" or p.get("local"):
            assert not (p.get("local") and p["wire"] in req.url.params), p["wire"]
            continue
        v = _val(p)
        got = req.url.params.get_list(p["wire"])
        if isinstance(v, list):
            want = [",".join(str(x) for x in v)] if p.get("csv") else [str(x) for x in v]
        elif isinstance(v, bool):
            want = ["true" if v else "false"]
        else:
            want = [str(v)]
        assert got == want, (p["wire"], got, want)
    if op["body"]:
        b = _body(op)
        if op["body"]["kind"] == "json":
            assert json.loads(req.content) == b
        elif op["body"]["kind"] == "multipart":
            assert b"multipart/form-data" in req.headers["content-type"].encode() and b'name="k"' in req.content
        elif op["body"]["kind"] == "form":
            assert dict(httpx.QueryParams(req.content.decode())) == {"k": "v"}
        else:
            assert req.content == b.encode()
    else:
        assert not req.content
    assert json.loads(out) == {"a": [1]}  # nulls / empty values trimmed


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_gating_and_meta(name):
    op = BY[name]
    app = _app(grant=None)
    tool = app._tool_manager.get_tool(name)
    gated = True
    assert tool.meta["requiresExplicitGrant"] is gated
    assert tool.annotations.readOnlyHint is (op["cls"] in ("read", "restricted_read"))
    if op["method"] == "DELETE":
        assert tool.annotations.destructiveHint is True
    if not gated:
        return
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().mock(return_value=httpx.Response(200, json={}))
        assert "unauthorized" in _text(await app.call_tool(name, _args(op)))
        app2 = _app(grant=lambda n: n == name)
        assert "confirm" not in {p.name for p in __import__("inspect").signature(app2._tool_manager.get_tool(name).fn).parameters.values()}
        # grant for a different tool must not unlock this one
        app3 = _app(grant=lambda n: n != name)
        assert "unauthorized" in _text(await app3.call_tool(name, _args(op)))
        assert route.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(BY))
async def test_error_envelope(name):
    op = BY[name]
    app = _app()
    for status, code in ((404, "not_found"), (429, "rate_limited"), (500, "upstream_error")):
        with respx.mock() as mock:
            mock.route(method=op["method"], path=_expected_path(op)).mock(
                return_value=httpx.Response(status, json={"message": "boom"}))
            data = json.loads(_text(await app.call_tool(name, _args(op))))
        assert data["error"]["code"] == code and data["error"]["http_status"] == status
        if status == 429:
            assert data["error"]["retryable"] is True  # a write that got a 429 was not carried out
        else:
            assert data["error"]["retryable"] is (status != 404 and op["method"] == "GET")


def test_registry_complete_and_unique():
    app = _app()
    names = [t.name for t in app._tool_manager.list_tools()]
    assert len(OPS) == len(BY)
    assert set(BY) <= set(names)


def test_slim_caps():
    big = {"items": [{"id": i, "v": None} for i in range(200)], "s": "x" * 5000}
    out = json.loads(G.render(big))
    assert len(out["items"]) == G.MAX_ITEMS + 1 and "_truncated" in out["items"][-1]
    assert len(out["s"]) <= G.MAX_STR + 1
    huge = {"k%d" % i: "y" * 500 for i in range(200)}
    assert json.loads(G.render(huge))["truncated"] is True


@pytest.mark.asyncio
async def test_path_param_injection_rejected():
    cand = [(o, p) for o in OPS if o["cls"] == "read" for p in o["params"]
            if p["loc"] == "path" and p["type"] == "string" and not p.get("enum")]
    if not cand:
        pytest.skip("no string path parameters")
    op, pp = cand[0]
    app = _app()
    a = _args(op)
    a[pp["py"]] = "../x"
    with respx.mock(assert_all_called=False) as mock:
        route = mock.route().mock(return_value=httpx.Response(200, json={}))
        assert "invalid_argument" in _text(await app.call_tool(op["name"], a))
        assert route.call_count == 0


def test_default_registration_hides_gated_tools():
    app = FastMCP("t")
    G.register(app, FACTORY)  # no grant gate -> nothing generated is visible (reads included)
    names = {t.name for t in app._tool_manager.list_tools()}
    assert names == set()
