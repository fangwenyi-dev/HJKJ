# -*- coding: utf-8 -*-
"""v2.9.4 深审复核修复回归（2026-12-29）。

覆盖四项确认缺陷的根因修复：
  INT-1  hub 绑定/成员管理面要求 HA 管理员（5 视图）+ /devices 他集成条目收窄；
  INT-2  涂鸦 _abort_tuya_flow 把 gone(404) 也视为已清理 ⇒ already_configured
         分支不再残留死 flow 的活动记录；
  CORE-1 发现代理恰好 64KB 的压线完整行不再吞掉下一条合法帧；
  WEB-293-1 位置大数字的单位 span 在无感刷新路径同步回写（首屏缺失→有值不再丢 %）。

纪律：行为测试跑真方法体（json 捕获回包），不把被测逻辑换成计数桩；
极简测试桩（无 .get）维持旧行为，与 api._is_admin_request 的兼容口径一致。
"""
import asyncio
import importlib.util
import io
from pathlib import Path

import pytest

from custom_components.window_controller_gateway import api
from custom_components.window_controller_gateway.const import DOMAIN, HUB_DATA_KEY

PKG = Path(__file__).resolve().parents[1]


# ── 共用假件 ──────────────────────────────────────────────────────────

class _FakeClient:
    def __init__(self):
        self.calls = []

    async def maybe_refresh_members(self):
        self.calls.append(("maybe_refresh_members",))

    async def list_members(self):
        self.calls.append(("list_members",))
        return True

    async def remove_member(self, mid):
        self.calls.append(("remove_member", mid))
        return True

    async def refresh_bind_code(self, kind="owner"):
        self.calls.append(("refresh_bind_code", kind))
        return True

    async def set_member_alias(self, mid, name):
        self.calls.append(("set_member_alias", mid, name))
        return True

    def status_view(self):
        return {"connected": True, "bindCode": "111111", "members": [],
                "membersSupported": True}


class _FakeHass:
    def __init__(self, client=None):
        self.data = {DOMAIN: {} if client is None else {HUB_DATA_KEY: client}}


class _Req:
    """带映射语义的请求桩：.get 存在 ⇒ 走生产 fail-closed 判据。"""

    def __init__(self, hass, user=None, payload=None, query=None):
        self.app = {"hass": hass}
        self._user = user
        self._payload = payload
        self.query = query or {}

    def get(self, key, default=None):
        if key == "hass_user":
            return self._user
        return default

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


class _LegacyReq:
    """极简旧桩：无 .get ⇒ 维持旧行为（放行），认证闸由 requires_auth 承担。"""

    def __init__(self, hass, payload=None):
        self.app = {"hass": hass}
        self._payload = payload

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _capture(view):
    out = {}

    def json(message, status_code=200):
        out["body"] = message
        out["status"] = status_code
        return (message, status_code)

    view.json = json
    return out


def _run(coro):
    return asyncio.run(coro)


# ── INT-1a：_is_admin_request 判据 ────────────────────────────────────

def test_admin_gate_legacy_stub_without_get_still_allowed():
    assert api._is_admin_request(_LegacyReq(_FakeHass())) is True


def test_admin_gate_dict_user():
    hass = _FakeHass()
    assert api._is_admin_request(_Req(hass, user={"is_admin": True})) is True
    assert api._is_admin_request(_Req(hass, user={"is_admin": False})) is False


def test_admin_gate_object_user():
    class U:
        is_admin = True
    assert api._is_admin_request(_Req(_FakeHass(), user=U())) is True


def test_admin_gate_missing_user_fail_closed():
    assert api._is_admin_request(_Req(_FakeHass(), user=None)) is False


def test_admin_gate_mapping_read_error_fail_closed():
    class Bad:
        def get(self, key, default=None):
            raise RuntimeError("boom")
    assert api._is_admin_request(Bad()) is False


# ── INT-1b：五个 hub 视图非管理员 403、管理员放行 ─────────────────────

def _hub_views_and_calls():
    return [
        (api.WindowGatewayHubView(), "get", "maybe_refresh_members"),
        (api.WindowGatewayHubBindCodeView(), "post", "refresh_bind_code"),
        (api.WindowGatewayHubMembersView(), "get", "list_members"),
        (api.WindowGatewayHubMemberRemoveView(), "post", "remove_member"),
        (api.WindowGatewayHubMemberRenameView(), "post", "set_member_alias"),
    ]


@pytest.mark.parametrize("idx", range(5))
def test_hub_views_non_admin_get_403_and_no_client_call(idx):
    client = _FakeClient()
    hass = _FakeHass(client)
    view, method, _ = _hub_views_and_calls()[idx]
    out = _capture(view)
    req = _Req(hass, user={"is_admin": False}, payload={"mid": "m1", "name": "x"})
    _run(getattr(view, method)(req))
    assert out["status"] == 403, out
    assert out["body"].get("adminRequired") is True
    assert out["body"].get("error") == "admin_required"
    assert client.calls == [], "非管理员不得触发任何 hub 客户端调用"


@pytest.mark.parametrize("idx", range(5))
def test_hub_views_admin_passes_through(idx):
    client = _FakeClient()
    hass = _FakeHass(client)
    view, method, expect_call = _hub_views_and_calls()[idx]
    out = _capture(view)
    req = _Req(hass, user={"is_admin": True}, payload={"mid": "m1", "name": "x"})
    _run(getattr(view, method)(req))
    assert out["status"] == 200, out
    assert any(c[0] == expect_call for c in client.calls), client.calls


def test_hub_get_legacy_stub_still_works():
    client = _FakeClient()
    view = api.WindowGatewayHubView()
    out = _capture(view)
    _run(view.get(_LegacyReq(_FakeHass(client))))
    assert out["status"] == 200
    assert ("maybe_refresh_members",) in client.calls


# ── INT-1c：/devices 他集成条目收窄 ───────────────────────────────────

class _CE:
    def __init__(self, entries):
        self._entries = entries

    def async_get_entry(self, entry_id):
        return self._entries.get(entry_id)


class _Entry:
    def __init__(self, domain):
        self.domain = domain


def test_devices_foreign_entry_returns_empty():
    hass = _FakeHass()
    hass.config_entries = _CE({"foreign": _Entry("other_integration")})
    view = api.WindowGatewayDevicesView()
    out = _capture(view)
    req = _Req(hass, user={"is_admin": False},
               query={"config_entry_id": "foreign"})
    _run(view.get(req))
    assert out["status"] == 200
    assert out["body"] == []


def test_devices_unknown_entry_returns_empty():
    hass = _FakeHass()
    hass.config_entries = _CE({})
    view = api.WindowGatewayDevicesView()
    out = _capture(view)
    req = _Req(hass, user={"is_admin": False},
               query={"config_entry_id": "ghost"})
    _run(view.get(req))
    assert out["body"] == []


def test_devices_own_entry_not_narrowed():
    # 本集成条目不被收窄逻辑拦截（后续注册表路径由既有测试覆盖；
    # 这里只验证收窄闸不误伤：fake dr/er 返回 None ⇒ 走到 iter_devices 才停）。
    hass = _FakeHass()
    hass.config_entries = _CE({"own": _Entry(DOMAIN)})
    view = api.WindowGatewayDevicesView()
    out = _capture(view)
    req = _Req(hass, user={"is_admin": False},
               query={"config_entry_id": "own"})
    with pytest.raises(AttributeError):
        _run(view.get(req))  # iter_devices(None).devices 抛错＝已通过收窄闸
    assert "body" not in out or out["body"] != []


# ── INT-2：涂鸦 gone 也视为已清理 ─────────────────────────────────────

import tuya_cloud_agent as agent_mod  # noqa: E402


def _bare_agent():
    return object.__new__(agent_mod.TuyaCloudAgent)


def test_abort_tuya_flow_gone_counts_as_cleaned():
    a = _bare_agent()
    a._delete_tuya_flow = lambda fid: "gone"
    assert a._abort_tuya_flow("f" * 32) is True


def test_abort_tuya_flow_deleted_still_true():
    a = _bare_agent()
    a._delete_tuya_flow = lambda fid: "deleted"
    assert a._abort_tuya_flow("f" * 32) is True


def test_abort_tuya_flow_bad_id_still_false():
    a = _bare_agent()
    a._delete_tuya_flow = lambda fid: "deleted"
    assert a._abort_tuya_flow("bad id!") is False


def test_already_configured_gone_clears_active_flow_record():
    a = _bare_agent()
    cleared = []
    a._require_tuya_integration_ready = lambda: None
    a._bridge_entries = lambda: [object()]
    a._delete_tuya_flow = lambda fid: "gone"
    a._clear_active_flow = lambda fid=None: cleared.append(fid)
    with pytest.raises(agent_mod.AgentError) as ei:
        a._submit_tuya_api_key_locked("f" * 32, "k" * 40)
    assert getattr(ei.value, "code", None) == "already_configured" or \
        "already_configured" in str(getattr(ei.value, "args", ""))
    assert cleared == ["f" * 32], "flow 已 404 时活动记录必须被清理"


# ── CORE-1：发现代理 64KB 压线行边界 ──────────────────────────────────

def _load_proxy_mod():
    path = PKG / "gateway_discovery_proxy.py"
    spec = importlib.util.spec_from_file_location("gdp_v294", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeProc:
    def __init__(self, data):
        self.stdout = io.BytesIO(data)

    def poll(self):
        return 0

    def wait(self):
        return 0

    def kill(self):
        pass


def _proxy_run(monkeypatch, mod, data):
    seen = []
    fake = _FakeProc(data)
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: fake)
    proxy = mod.DiscoveryProxy(
        list_entries=lambda: [], create_ears=lambda: "exists",
        republish=lambda raw: True, log=lambda *a: None)
    proxy.handle_line = lambda raw: seen.append(raw)
    proxy.run_subprocess(["mosquitto_sub"])
    return seen


def test_exact_64kb_complete_line_keeps_next_frame(monkeypatch):
    mod = _load_proxy_mod()
    line1 = b"x" * mod.MAX_LINE_BYTES          # 恰好压线：payload 64KB + \n
    line2 = b"gateway/rpt_rsp {\"ok\":1}\n"
    seen = _proxy_run(monkeypatch, mod, line1 + b"\n" + line2)
    assert len(seen) == 2, "压线完整行与其后合法帧都必须送达"
    assert seen[1].startswith("gateway/rpt_rsp")


def test_truly_oversized_line_dropped_but_next_survives(monkeypatch):
    mod = _load_proxy_mod()
    line1 = b"x" * (mod.MAX_LINE_BYTES + 5000)  # 真超长
    line2 = b"gateway/rpt_rsp {\"ok\":1}\n"
    seen = _proxy_run(monkeypatch, mod, line1 + b"\n" + line2)
    assert seen == [line2.decode("utf-8", "replace").rstrip("\n")] or \
        len(seen) == 1 and seen[0].startswith("gateway/rpt_rsp")


def test_short_line_unaffected(monkeypatch):
    mod = _load_proxy_mod()
    seen = _proxy_run(monkeypatch, mod, b"gateway/rpt_rsp {\"a\":1}\n")
    assert len(seen) == 1


# ── WEB-293-1：位置单位回写 + INT-1 前端 403 降级（静态锚点）──────────

JS = (PKG / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


def test_web_position_unit_written_on_silent_refresh():
    assert "posUnitEl" in JS
    assert "dev-position-unit" in JS
    # 单位回写与数字同守卫（!interacting），有效位置写 '%'、缺失写 ''
    idx = JS.index("posUnitEl")
    block = JS[idx:idx + 700]
    assert "!interacting" in block
    assert "'%'" in block and "''" in block


def test_web_hub_403_degrades_to_admin_required():
    assert "adminRequired" in JS
    assert "需要管理员账号" in JS
    assert JS.count("此操作需要 HA 管理员权限") >= 4, \
        "四个 hub 管理 POST 都应有 403 提示"
    assert "resp.status === 403" in JS
