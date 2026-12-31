"""ha_client URL 拼接回归钉桩（2026-09-11 真机 404 事故）。

真机现象：Web debug「真执行：打开办公室射灯」回「抱歉，没找到这个设备」——
curl 实证所有 HA REST 都打在 /api/api/... → HA 404 {"message":"Not Found"}
被话术层误译。根因：默认 base=http://supervisor/core/api 本身即 API 根
（网关 ha_api 定式 base+path 恒一个 /api），而 ha_client 7 处调用点又各拼
`/api/...`；且 refresh_states 用 status<500 判"可达"，404 也被点亮，状态灯
失明。本测试钉三件事不回退：
① 任一 base 写法（supervisor / 直连带 /api / 直连不带）都收敛为恰好一个 /api；
② 全部请求 URL 无双 /api；
③ states 探面对 404 判不可达（真机形态回归时健康灯必须变红而非假绿）。
"""
import asyncio

import aiohttp
import pytest
from aiohttp import web

from core import ha_client as hc_mod
from core.ha_client import HAClient

SUP = "http://supervisor/core/api"
# 终态 URL 口径：supervisor base 自身即 API 根，最终形态就是 SUP + "/子路径"
# （/api 只出现一次——由 base 提供），这是本回归的存在意义。
SUPAPI = "http://supervisor/core/api"


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload if payload is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, *a, **kw):
        return self._payload

    async def text(self):
        import json as _j
        return _j.dumps(self._payload)

    async def read(self):
        return b""


class _Session:
    """记录请求 URL 的假 aiohttp session。"""

    def __init__(self, status=200, payload=None):
        self.urls = []
        self.calls = []
        self.status = status
        self.payload = payload

    def get(self, url, **kw):
        self.urls.append(("GET", url))
        self.calls.append(("GET", url, kw))
        return _Resp(self.status, self.payload)

    def post(self, url, **kw):
        self.urls.append(("POST", url))
        self.calls.append(("POST", url, kw))
        return _Resp(self.status, self.payload)

    def request(self, method, url, **kw):
        self.urls.append((method, url))
        self.calls.append((method, url, kw))
        return _Resp(self.status, self.payload)


@pytest.fixture(autouse=True)
def _token_env(monkeypatch):
    monkeypatch.setenv("HUIJIAN_HA_TOKEN", "test-token")


def _client(base, session):
    c = HAClient(session=session)
    c.base = base.rstrip("/")
    return c


@pytest.mark.parametrize("base,expect", [
    (SUP, SUPAPI + "/intent/handle"),                       # supervisor 代理形态
    ("http://192.168.1.5:8123",                             # 直连（E2E 旧配置）
     "http://192.168.1.5:8123/api/intent/handle"),
    ("http://192.168.1.5:8123/api",                         # 直连带 /api 不设防
     "http://192.168.1.5:8123/api/intent/handle"),
    (SUP + "/", SUPAPI + "/intent/handle"),                 # 尾斜杠由 rstrip 吃掉
])
def test_url_normalizes_to_exactly_one_api(base, expect):
    c = _client(base, _Session())
    assert c._url("/api/intent/handle") == expect
    assert "/api/api" not in expect
    # 双保险：_url 的输出永远不含重复段
    assert "/api/api" not in c._url("/api/intent/handle")


def test_default_base_env_shape(monkeypatch):
    """const 默认值必须保持 supervisor 定式（含 /api 的 API 根）。"""
    monkeypatch.delenv("HUIJIAN_HA_API", raising=False)
    assert hc_mod.const.HA_API_DEFAULT == SUP
    c = HAClient(session=_Session())          # __init__ 读 env → base=…/core/api
    assert c.base == SUP
    assert c._url("/api/states") == SUPAPI + "/states"


def test_every_call_site_single_api():
    """7 个调用点全量走一遍：捕获 URL 断言无一 /api/api 且路径正确。"""
    s = _Session(200, [])
    c = _client(SUP, s)

    async def _drive():
        await c.handle_intent("HassTurnOn", {"name": "x"})
        await c.refresh_states(force=True)   # 内部会带一次 _load_registries
        await c.get_config()
        await c.fire_event("huijian_turn", {"a": 1})
    asyncio.run(_drive())
    urls = [u for _, u in s.urls]
    assert urls == [
        SUPAPI + "/intent/handle",
        SUPAPI + "/states",
        SUPAPI + "/config/area_registry/list",
        SUPAPI + "/config/entity_registry/list",
        SUPAPI + "/config",
        SUPAPI + "/events/huijian_turn",
    ], "调用点 URL 集合漂移（新增端点须同步本清单）"
    assert all("/api/api" not in u for u in urls)


def test_legacy_fallback_url_also_clean():
    """主端点 404 → legacy 回落 POST /api/intent/<name> 同样不得双拼。"""
    s = _Session(404, {"message": "Not Found"})
    c = _client(SUP, s)
    asyncio.run(c.handle_intent("TurnDeviceOn", {}))
    assert s.urls[-1] == ("POST", SUPAPI + "/intent/TurnDeviceOn")
    assert all("/api/api" not in u for _, u in s.urls)


def test_states_404_does_not_light_reachable():
    """真机事故形态：路径错→404。健康灯必须红；401（URL 对鉴权错）算可达。"""
    c404 = _client(SUP + "/api/api", _Session(404, {"message": "Not Found"}))

    async def _t404():
        await c404.refresh_states(force=True)
    asyncio.run(_t404())
    assert c404.reachable is False, "404 点亮 reachable 即回退到本事故盲区"

    c401 = _client(SUP, _Session(401, {"message": "Unauthorized"}))

    async def _t401():
        await c401.refresh_states(force=True)
    asyncio.run(_t401())
    assert c401.reachable is True


def test_rest_helpers_forward_optional_headers_and_keep_defaults():
    """MA 配置流程要靠真实 aiohttp 请求带上 HA-Frontend-Base。"""
    s = _Session(200, {"success": True, "flow_id": "abc12345"})
    c = _client(SUP, s)
    base = {"HA-Frontend-Base": "https://ha.example.com"}

    async def _drive():
        got = await c.rest_get("/api/config/config_entries/flow/abc12345", headers=base)
        wrote = await c.rest_write(
            "POST", "/api/config/config_entries/flow",
            {"handler": "music_assistant"}, headers=base)
        return got, wrote

    got, wrote = asyncio.run(_drive())
    assert got and wrote["success"] is True
    assert s.calls[0][2]["headers"] == base
    assert s.calls[1][2]["headers"] == base
    assert s.calls[1][2]["json"] == {"handler": "music_assistant"}
    # 不传 headers 时不额外注入空 header（保持原有调用语义）
    s2 = _Session(200, {})
    asyncio.run(_client(SUP, s2).rest_get("/api/config"))
    assert "headers" not in s2.calls[0][2]


def test_rest_get_status_real_aiohttp_preserves_status_and_merges_headers():
    """真实 aiohttp：新方法保留 HTTP 状态/JSON；session 默认头与自定义头合并。"""
    seen = []

    async def _ok(request):
        seen.append({k.lower(): v for k, v in request.headers.items()})
        return web.json_response({"flow_id": "abc12345", "type": "form"})

    async def _missing(request):
        return web.json_response({"message": "Flow not found"}, status=404)

    async def _error(request):
        return web.Response(text="internal error", status=500)

    async def _unauthorized(request):
        return web.json_response({"message": "Unauthorized"}, status=401)

    async def _forbidden(request):
        return web.json_response({"message": "Forbidden"}, status=403)

    async def _bad_json(request):
        return web.Response(text="not-json", status=200)

    async def _go():
        app = web.Application()
        app.router.add_get("/api/config/config_entries/flow/abc12345", _ok)
        app.router.add_get("/api/config/config_entries/flow/miss12345", _missing)
        app.router.add_get("/api/config/config_entries/flow/error12345", _error)
        app.router.add_get("/api/config/config_entries/flow/unauth12345", _unauthorized)
        app.router.add_get("/api/config/config_entries/flow/forbid12345", _forbidden)
        app.router.add_get("/api/config/config_entries/flow/badjson12345", _bad_json)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession(headers={
                    "Authorization": "Bearer real-token",
                    "Content-Type": "application/json"}) as session:
                c = HAClient(session=session)
                c.base = f"http://127.0.0.1:{port}"
                custom = {"HA-Frontend-Base": "https://ha.example.com"}
                ok = await c.rest_get_status(
                    "/api/config/config_entries/flow/abc12345", headers=custom)
                missing = await c.rest_get_status(
                    "/api/config/config_entries/flow/miss12345")
                error = await c.rest_get_status(
                    "/api/config/config_entries/flow/error12345")
                unauthorized = await c.rest_get_status(
                    "/api/config/config_entries/flow/unauth12345")
                forbidden = await c.rest_get_status(
                    "/api/config/config_entries/flow/forbid12345")
                bad_json = await c.rest_get_status(
                    "/api/config/config_entries/flow/badjson12345")
                legacy_ok = await c.rest_get(
                    "/api/config/config_entries/flow/abc12345", headers=custom)
                legacy_missing = await c.rest_get(
                    "/api/config/config_entries/flow/miss12345")
                return (ok, missing, error, unauthorized, forbidden, bad_json,
                        legacy_ok, legacy_missing)
        finally:
            await runner.cleanup()

    (ok, missing, error, unauthorized, forbidden, bad_json,
     legacy_ok, legacy_missing) = asyncio.run(_go())
    assert ok == {"ok": True, "status": 200,
                  "data": {"flow_id": "abc12345", "type": "form"}}
    assert missing["ok"] is False and missing["status"] == 404 and missing["error"]
    assert error["ok"] is False and error["status"] == 500
    assert unauthorized["ok"] is False and unauthorized["status"] == 401
    assert forbidden["ok"] is False and forbidden["status"] == 403
    assert bad_json["ok"] is False and bad_json["status"] == 200 and bad_json["error"]
    # 兼容契约：rest_get 仍正常返 JSON、非 200 折叠 None
    assert legacy_ok == {"flow_id": "abc12345", "type": "form"}
    assert legacy_missing is None
    # 新方法与旧方法都保持 session 默认头 + 单次请求头合并
    assert len(seen) == 2
    for headers in seen:
        assert headers.get("authorization") == "Bearer real-token"
        assert headers.get("content-type") == "application/json"
        assert headers.get("ha-frontend-base") == "https://ha.example.com"


def test_rest_get_status_timeout_and_connection_failure_have_no_status():
    async def _slow(request):
        await asyncio.sleep(0.25)
        return web.json_response({"flow_id": "abc12345"})

    async def _go():
        app = web.Application()
        app.router.add_get("/api/config/config_entries/flow/slow12345", _slow)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                c = HAClient(session=session)
                c.base = f"http://127.0.0.1:{port}"
                status = await c.rest_get_status(
                    "/api/config/config_entries/flow/slow12345", timeout=0.05)
                legacy = await c.rest_get(
                    "/api/config/config_entries/flow/slow12345", timeout=0.05)
                return status, legacy
        finally:
            await runner.cleanup()

    timed, legacy_timed = asyncio.run(_go())
    assert timed["ok"] is False and timed["status"] is None
    assert "超时" in timed["error"]
    assert legacy_timed is None

    class _BoomSession:
        def get(self, url, **kw):
            raise aiohttp.ClientConnectionError("secret-token-should-not-leak")

    failed = asyncio.run(_client(SUP, _BoomSession()).rest_get_status(
        "/api/config/config_entries/flow/abc12345"))
    assert failed["ok"] is False and failed["status"] is None
    assert failed["error"]
    assert "secret-token" not in failed["error"]


def test_rest_write_status_preserves_http_status_and_data():
    """v1.7.28：配置流程写请求的 404 必须保留（前端据此解除卡死的表单）。"""
    async def _missing(request):
        return web.json_response({"message": "Flow not found"}, status=404)

    async def _ok(request):
        return web.json_response({"flow_id": "abc12345", "type": "form"})

    async def _go():
        app = web.Application()
        app.router.add_post("/api/x/missing12345", _missing)
        app.router.add_post("/api/x/ok12345", _ok)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession(
                    headers={"Authorization": "Bearer secret"}) as session:
                c = HAClient(session=session)
                c.base = f"http://127.0.0.1:{port}"
                missing = await c.rest_write_status(
                    "POST", "/api/x/missing12345", {"a": 1})
                ok = await c.rest_write_status(
                    "POST", "/api/x/ok12345", {"a": 1})
                return missing, ok
        finally:
            await runner.cleanup()

    missing, ok = asyncio.run(_go())
    assert missing["ok"] is False and missing["status"] == 404
    assert missing["data"]["message"] == "Flow not found"
    assert ok["ok"] is True and ok["status"] == 200
    assert ok["data"]["type"] == "form"
