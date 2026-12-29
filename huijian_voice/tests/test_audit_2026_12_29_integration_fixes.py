# -*- coding: utf-8 -*-
"""2026-12-29 语音加载项深审：集成侧 M11/M12/L9-L13 回归钉。

钉桩纪律沿用本仓惯例（homeassistant 不在测试环境）：
  · core.mdns 真 import 真跑（替身只换 zeroconf 模块）；
  · 集成侧模块依赖 HA/aioesphomeapi，整包不可导入 → AST 摘单函数/类执行
    （不复制逻辑），self/请求/hass/config_entries 用最小替身；
  · 行为臂为主，源码/翻译静态断言只钉"分支确实接上"的部分。
"""
import ast
import asyncio
import hashlib
import json
import logging
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1]
CC = HERE / "custom_components" / "huijian_ai"
INIT_PY = CC / "__init__.py"
API_PY = CC / "api.py"
HTTP_PY = CC / "huijian" / "http.py"
CF_PY = CC / "config_flow.py"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _top_nodes(path: Path, names: set[str]) -> list[ast.stmt]:
    tree = ast.parse(_source(path))
    out: list[ast.stmt] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name in names:
                out.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(getattr(t, "id", None) in names for t in targets):
                out.append(node)
    return out


def _exec_nodes(path: Path, names, ns: dict | None = None) -> dict:
    """按原顺序 exec 顶层函数/类/常量（不复制实现）。"""
    src = _source(path)
    nodes = _top_nodes(path, set(names))
    assert nodes, f"{path} 找不到 {sorted(names)}"
    body = "from __future__ import annotations\n\n" + "\n\n".join(
        ast.get_source_segment(src, n) for n in nodes
    )
    out = dict(ns or {})
    exec(compile(body, str(path), "exec"), out)  # noqa: S102
    return out


class _BaseView:
    """HomeAssistantView 的最小替身：json/json_message 返回 (status, data)。"""

    def json(self, data, status_code=200):
        return status_code, data

    def json_message(self, message, status_code=200):
        return status_code, {"message": message}


def _admin_user():
    return SimpleNamespace(is_admin=True)


def _normal_user():
    return SimpleNamespace(is_admin=False)


# ════════════════════════════════════════════════════════════════════
#  M11：只在最后一个 loaded 条目卸载时复位域级全局 manager
# ════════════════════════════════════════════════════════════════════
def test_m11_unload_only_resets_globals_when_last_loaded_entry():
    events: list = []

    async def cleanup(entry):
        events.append(("cleanup", entry.entry_id))

    ns = _exec_nodes(
        INIT_PY,
        {"_has_other_loaded_entries", "async_unload_entry"},
        {
            "DOMAIN": "huijian_ai",
            "get_entry_data": lambda hass, entry: {},
            "cleanup_instance": cleanup,
            "reset_automation_globals": lambda: events.append(("reset_auto",)),
            "reset_voice_scene_globals": lambda: events.append(("reset_scene",)),
        },
    )

    def entry(eid):
        return SimpleNamespace(
            entry_id=eid, data={}, runtime_data=SimpleNamespace(loaded_platforms=set())
        )

    class _Entries:
        def __init__(self, loaded):
            self.loaded = loaded

        async def async_unload_platforms(self, ent, platforms):
            return True

        def async_loaded_entries(self, domain):
            return list(self.loaded)

    e1, e2 = entry("e1"), entry("e2")
    ce = _Entries([e1, e2])
    hass = SimpleNamespace(config_entries=ce)
    unload = ns["async_unload_entry"]

    # 卸 e1 时 e2 仍 LOADED：不得复位（e2 不会重新 setup，自动化会静默停摆）
    assert asyncio.run(unload(hass, e1)) is True
    assert [e for e in events if e[0] != "cleanup"] == [], (
        "还有别的 loaded 条目却 reset 了域级全局 manager/scene"
    )

    # 卸最后一个 e2：允许复位
    ce.loaded = [e2]
    assert asyncio.run(unload(hass, e2)) is True
    assert events.count(("reset_auto",)) == 1
    assert events.count(("reset_scene",)) == 1


# ════════════════════════════════════════════════════════════════════
#  M12：配置级/破坏性端点必须 HA 管理员
# ════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize(
    "path,cls",
    [
        (API_PY, "VoiceSceneDeleteView"),
        (API_PY, "AutomationDeleteView"),
        (HTTP_PY, "HuijianHttpView"),
    ],
)
def test_m12_is_admin_request_matrix(path, cls):
    ns = _exec_nodes(
        path,
        {cls},
        {"HomeAssistantView": _BaseView, "web": SimpleNamespace(Request=object)},
    )
    fn = getattr(ns[cls], "_is_admin_request")
    assert fn({"hass_user": _admin_user()}) is True
    assert fn({"hass_user": {"is_admin": True}}) is True
    assert fn({"hass_user": _normal_user()}) is False
    assert fn({"hass_user": {"is_admin": False}}) is False
    assert fn({}) is False, "能按映射取键但无 hass_user（生产请求）必须 fail-closed"
    assert fn({"hass_user": SimpleNamespace()}) is False

    class _LegacyStub:
        """无 .get 的极简测试桩（既有测试 _Req 的形状）。"""

    assert fn(_LegacyStub()) is True, "旧测试桩不得因缺 hass_user 而崩/全红"


def _req(user, payload=None, query=None):
    class _Req:
        def __init__(self):
            self._user = user
            self._payload = {} if payload is None else payload
            self.query = query or {}
            self.app = {}
            self.method = "POST"
            self.headers = {}

        def get(self, key, default=None):
            return self._user if key == "hass_user" else default

        async def json(self):
            return self._payload

    return _Req()


def test_m12_http_views_reject_non_admin_and_allow_admin():
    ns = _exec_nodes(
        HTTP_PY,
        {
            "_redact_setup_uuid",
            "HuijianHttpView",
            "HuijianRemoveView",
            "HuijianSatellitesView",
            "HuijianSatelliteOtaView",
            "HuijianSatelliteContinuousView",
        },
        {
            "HomeAssistantView": _BaseView,
            "web": SimpleNamespace(Request=object),
            "KEY_HASS": "hass",
            "DOMAIN": "huijian_ai",
            "_LOGGER": logging.getLogger("t.integration.fix.http"),
            "asyncio": asyncio,
            "hashlib": hashlib,
            "dr": SimpleNamespace(
                async_get=lambda hass: SimpleNamespace(
                    async_get_device=lambda **kw: None
                )
            ),
            "ar": SimpleNamespace(
                async_get=lambda hass: SimpleNamespace(
                    async_get_area=lambda aid: None
                )
            ),
            "_continuous_state": lambda hass, entry: None,
            "_continuous_diag": lambda hass, entry: "",
        },
    )

    # 非管理员：全部 403，且不触碰 store/设备
    for view_cls, method, req in [
        ("HuijianRemoveView", "delete", _req(_normal_user(), query={"speak_id": "x"})),
        ("HuijianSatellitesView", "get", _req(_normal_user())),
        (
            "HuijianSatelliteOtaView",
            "post",
            _req(_normal_user(), payload={"mac": "aa", "url": "http://192.168.1.9/fw"}),
        ),
        (
            "HuijianSatelliteContinuousView",
            "post",
            _req(_normal_user(), payload={"mac": "aa", "enabled": True}),
        ),
    ]:
        view = ns[view_cls]()
        status, data = asyncio.run(getattr(view, method)(req))
        assert status == 403, f"{view_cls}.{method} 非管理员未 403：{status} {data}"
        assert data.get("success") is False and "管理员" in data.get("error", "")

    # 管理员：放行到下一道参数校验/正常空响应
    req = _req(_admin_user(), query={})
    req.app = {"hass": SimpleNamespace()}
    status, data = asyncio.run(ns["HuijianRemoveView"]().delete(req))
    assert status == 400, "管理员被误拦或未走到 speak_id 校验"

    class _Entries:
        def async_loaded_entries(self, domain):
            return []

    hass = SimpleNamespace(data={}, config_entries=_Entries())
    req = _req(_admin_user())
    req.app = {"hass": hass}
    status, data = asyncio.run(ns["HuijianSatellitesView"]().get(req))
    assert status == 200 and data == {"devices": []}

    req = _req(_admin_user(), payload={})
    req.app = {"hass": SimpleNamespace()}
    for view_cls in ("HuijianSatelliteOtaView", "HuijianSatelliteContinuousView"):
        status, data = asyncio.run(getattr(ns[view_cls](), "post")(req))
        assert status == 200 and data.get("success") is False, (
            f"{view_cls} 管理员空 body 应走到业务校验而非 403：{status} {data}"
        )


def _api_ns():
    ns = _exec_nodes(
        API_PY,
        {
            "_extract_device_info",
            "_get_action_summary",
            "_validate_scene_body",
            "_validate_automation_actions",
            "_validate_trigger",
            "_action_to_text",
            "_trigger_to_text",
            "_extract_automation_info",
            "_entity_id_to_friendly",
            "_SCENE_INTENT_WHITELIST",
            "_TRIGGER_ENTITY_RE",
            "VoiceScenesListView",
            "VoiceSceneDeleteView",
            "AutomationsListView",
            "AutomationDeleteView",
        },
        {
            "HomeAssistantView": _BaseView,
            "web": SimpleNamespace(Request=object),
            "KEY_HASS": "hass",
            "DOMAIN": "huijian_ai",
            "_LOGGER": logging.getLogger("t.integration.fix.api"),
            "re": re,
            "asyncio": asyncio,
            "er": SimpleNamespace(
                async_get=lambda hass: SimpleNamespace(
                    async_get=lambda eid: None
                )
            ),
        },
    )
    return ns


class _SceneStore:
    def __init__(self, scenes=None):
        self.scenes = list(scenes or [])
        self.deleted = []
        self.updated = []

    async def get_all_scenes(self):
        return list(self.scenes)

    async def delete_scene(self, scene_id):
        self.deleted.append(scene_id)
        return True, "deleted"

    async def update_scene(self, scene_id, trigger_phrase=None, actions=None):
        self.updated.append((scene_id, trigger_phrase, actions))
        return True, "updated"


class _AutoStore:
    def __init__(self, automations=None):
        self.automations = list(automations or [])
        self.deleted = []
        self.updated = []

    async def get_all_automations(self):
        return list(self.automations)

    async def get_automation(self, automation_id):
        return {"automation_id": automation_id, "trigger": {"entity_id": "sensor.t"}}

    async def delete_automation(self, automation_id):
        self.deleted.append(automation_id)
        return True, "deleted"

    async def update_automation(self, automation_id, trigger, actions):
        self.updated.append((automation_id, trigger, actions))
        return True, "updated"


class _Manager:
    async def async_refresh_tracked_entities(self):
        return None


def test_m12_voice_scene_delete_and_put_require_admin():
    ns = _api_ns()
    store = _SceneStore()
    ns["get_voice_scene_store"] = lambda hass: store
    view = ns["VoiceSceneDeleteView"]()

    req = _req(_normal_user())
    status, data = asyncio.run(view.delete(req, "s1"))
    assert status == 403 and data.get("success") is False
    status, data = asyncio.run(view.put(req, "s1"))
    assert status == 403 and data.get("success") is False
    assert store.deleted == [] and store.updated == [], "非管理员已产生副作用"

    admin = _req(_admin_user())
    admin.app = {"hass": SimpleNamespace()}
    status, data = asyncio.run(view.delete(admin, "s1"))
    assert status == 200 and data.get("success") is True and store.deleted == ["s1"]

    admin = _req(_admin_user(), payload={"trigger_phrase": "晚安"})
    admin.app = {"hass": SimpleNamespace()}
    status, data = asyncio.run(view.put(admin, "s1"))
    assert status == 200 and data.get("success") is True
    assert store.updated and store.updated[0][0] == "s1"


def test_m12_automation_delete_and_put_require_admin():
    ns = _api_ns()
    store = _AutoStore()
    ns["get_automation_store"] = lambda hass: store
    ns["get_automation_manager"] = lambda hass: _Manager()
    view = ns["AutomationDeleteView"]()

    req = _req(_normal_user())
    status, data = asyncio.run(view.delete(req, "a1"))
    assert status == 403 and data.get("success") is False
    status, data = asyncio.run(view.put(req, "a1"))
    assert status == 403 and data.get("success") is False
    assert store.deleted == [] and store.updated == [], "非管理员已产生副作用"

    admin = _req(_admin_user())
    admin.app = {"hass": SimpleNamespace()}
    status, data = asyncio.run(view.delete(admin, "a1"))
    assert status == 200 and data.get("success") is True and store.deleted == ["a1"]

    admin = _req(_admin_user(), payload={"trigger": {"entity_id": "sensor.t"}})
    admin.app = {"hass": SimpleNamespace()}
    status, data = asyncio.run(view.put(admin, "a1"))
    assert status == 200 and data.get("success") is True
    assert store.updated and store.updated[0][0] == "a1"


# ════════════════════════════════════════════════════════════════════
#  L10：legacy dict target / 坏 target 不再把列表打成 500
# ════════════════════════════════════════════════════════════════════
def test_l10_legacy_dict_target_helpers_do_not_raise():
    ns = _api_ns()
    target = {"area": "客厅", "devices": [{"name": "主灯", "domains": ["light"]}]}
    action = {"intent": "TurnDeviceOn", "params": {"target": target}}

    assert "客厅" in ns["_extract_device_info"](action)
    assert "客厅" in ns["_get_action_summary"](action)
    assert "打开" in ns["_action_to_text"](action)

    # 非 dict/list[dict] 的 legacy 脏形态：只跳过坏项，绝不抛
    for bad_target in ("x", 3, [None, "x"], {"devices": "bad"},
                       {"devices": [{"domains": "light"}]}):
        bad = {"intent": "TurnDeviceOn", "params": {"target": bad_target}}
        assert isinstance(ns["_extract_device_info"](bad), str)
        assert isinstance(ns["_get_action_summary"](bad), str)
        assert isinstance(ns["_action_to_text"](bad), str)

    info = ns["_extract_automation_info"](
        {"automation_id": "a", "trigger": ["x"], "actions": "bad"}, None
    )
    assert info["automation_id"] == "a"
    assert info["trigger_entity"] == "" and info["action_summaries"] == []


def test_l10_write_path_target_shape_validation():
    ns = _api_ns()
    vsb = ns["_validate_scene_body"]
    vaa = ns["_validate_automation_actions"]

    legacy = {"actions": [{"intent": "TurnDeviceOn",
                           "params": {"target": {"area": "客厅"}}}]}
    assert vsb(legacy) == "", "legacy dict target 必须继续可写（读取侧已归一）"
    assert vaa(legacy["actions"]) == ""

    for bad in ("x", 3, [None], [{"area": "a"}, "x"]):
        body = {"actions": [{"intent": "TurnDeviceOn",
                             "params": {"target": bad}}]}
        assert vsb(body) == "actions.target", bad
        assert vaa(body["actions"]) == "actions.target", bad


def test_l10_scene_list_degrades_single_bad_row():
    ns = _api_ns()

    class _Boom(dict):
        def get(self, key, default=None):
            if key == "actions":
                raise RuntimeError("boom")
            return super().get(key, default)

    good = {
        "scene_id": "s1",
        "trigger_phrase": "晚安",
        "actions": [{"intent": "TurnDeviceOn",
                     "params": {"target": {"area": "客厅",
                                           "devices": [{"name": "灯",
                                                        "domains": ["light"]}]}}}],
    }
    bad = _Boom(scene_id="s2", trigger_phrase="坏", created_at="")
    ns["get_voice_scene_store"] = lambda hass: _SceneStore([good, bad])
    req = _req(_normal_user())
    req.app = {"hass": SimpleNamespace()}

    status, data = asyncio.run(ns["VoiceScenesListView"]().get(req))
    assert status == 200 and data["success"] is True, f"单条坏场景打崩整表：{data}"
    rows = data["scenes"]
    assert [r["scene_id"] for r in rows] == ["s1", "s2"]
    assert rows[0]["action_summaries"] and "客厅" in rows[0]["action_summaries"][0]
    assert rows[1].get("error"), "坏行应降级并在结果里标明"


def test_l10_automation_list_degrades_single_bad_row():
    ns = _api_ns()

    class _BoomAuto(dict):
        def get(self, key, default=None):
            if key == "trigger":
                raise RuntimeError("boom")
            return super().get(key, default)

    good = {
        "automation_id": "a1",
        "trigger": {"entity_id": "sensor.t"},
        "actions": [{"intent": "TurnDeviceOn",
                     "params": {"target": {"area": "客厅",
                                           "devices": [{"name": "灯",
                                                        "domains": ["light"]}]}}}],
    }
    bad = _BoomAuto(automation_id="a2", created_at="")
    ns["get_automation_store"] = lambda hass: _AutoStore([good, bad])
    req = _req(_normal_user())
    req.app = {"hass": SimpleNamespace()}

    status, data = asyncio.run(ns["AutomationsListView"]().get(req))
    assert status == 200 and data["success"] is True, f"单条坏自动化打崩整表：{data}"
    rows = data["automations"]
    assert [r["automation_id"] for r in rows] == ["a1", "a2"]
    assert rows[0]["action_summaries"] and "客厅" in rows[0]["action_summaries"][0]
    assert rows[1].get("error"), "坏行应降级并在结果里标明"


# ════════════════════════════════════════════════════════════════════
#  L11：IPv6 字面量 host 的自动生成 WS 端点必须带方括号
# ════════════════════════════════════════════════════════════════════
def test_l11_ipv6_endpoint_helpers_bracket_host():
    ns = _exec_nodes(CF_PY, {"_voice_endpoint_url"}, {"VOICE_WS_PORT": 8000})
    build = ns["_voice_endpoint_url"]
    assert build("fe80::1", "stt") == "ws://[fe80::1]:8000/xiaozhi/v1/stt"
    assert build("[fe80::1]", "llm") == "ws://[fe80::1]:8000/xiaozhi/v1/llm"
    assert build("192.168.1.91", "tts") == "ws://192.168.1.91:8000/xiaozhi/v1/tts"

    init_ns = _exec_nodes(
        INIT_PY,
        {"_assist_default_data"},
        {
            "get_url": lambda hass, prefer_external=False: "http://[2001:db8::1]:8123",
            "VOICE_CHANNELS": ("llm", "stt", "tts"),
            "VOICE_WS_PORT": 8000,
            "CONF_CONFIG_TYPE": "config_type",
            "CONF_MCP_ENDPOINT": "mcp_endpoint",
        },
    )
    data = init_ns["_assist_default_data"](object())
    assert data["llm_endpoint"] == "ws://[2001:db8::1]:8000/xiaozhi/v1/llm"
    assert data["stt_endpoint"] == "ws://[2001:db8::1]:8000/xiaozhi/v1/stt"
    assert data["tts_endpoint"] == "ws://[2001:db8::1]:8000/xiaozhi/v1/tts"


# ════════════════════════════════════════════════════════════════════
#  L12：Options Flow 设置入口可达 + 翻译齐全
# ════════════════════════════════════════════════════════════════════
def test_l12_options_entry_reachable_and_translated():
    src = _source(CF_PY)
    tree = ast.parse(src)
    init = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "async_step_init"
    )
    seg = ast.get_source_segment(src, init)
    assert 'vol.Optional("to_options"' in seg, "schema 缺入口字段 ⇒ 设置步骤仍不可达"
    assert 'user_input.get("to_options"' in seg
    assert "async_step_options" in seg

    for name in ("en.json", "zh-Hans.json"):
        data = json.loads(_source(CC / "translations" / name))
        init_data = data["options"]["step"]["init"]["data"]
        assert "to_options" in init_data, f"{name} 缺 to_options 文案"
        options_data = data["options"]["step"]["options"].get("data", {})
        for key in ("allow_service_calls", "subscribe_logs", "debounce_minutes",
                    "tts_entity_id", "stt_entity_id"):
            assert key in options_data, f"{name} options.data 缺 {key}"


# ════════════════════════════════════════════════════════════════════
#  L13：配网一次性 UUID 日志脱敏（waiting / invalid signature / timeout）
# ════════════════════════════════════════════════════════════════════
def test_l13_setup_uuid_logs_are_redacted():
    red = _exec_nodes(
        HTTP_PY, {"_redact_setup_uuid"}, {"hashlib": hashlib}
    )["_redact_setup_uuid"]
    raw = "0123456789abcdef0123456789abcdef"
    out = red(raw)
    assert raw not in out and out != raw
    assert out.endswith("len=32") and "***" in out
    assert red(raw) == out, "同一 uuid 的日志引用必须稳定可关联"
    assert red("") == "<empty>"

    cf = _source(CF_PY)
    i = cf.index('"Waiting for setup data')
    assert "_redact_setup_uuid(uuid)" in cf[i:i + 120], "Waiting 日志仍打明文 uuid"
    j = cf.index('"Timeout waiting for setup data for')
    assert "_redact_setup_uuid(self.setup_uuid)" in cf[j:j + 300], (
        "超时日志仍打明文 uuid"
    )

    http = _source(HTTP_PY)
    k = http.index("Setup request with invalid signature")
    assert "_redact_setup_uuid(uuid)" in http[k:k + 300], (
        "invalid signature 日志仍打明文 uuid"
    )


# ════════════════════════════════════════════════════════════════════
#  L9：mDNS 未尝试保持 inert / 失败启动可重试 / 地址变化仍 close+start
# ════════════════════════════════════════════════════════════════════
def _install_fake_zeroconf(fail: list[bool]):
    mod = types.ModuleType("zeroconf")

    class ServiceInfo:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class Zeroconf:
        instances: list = []

        def __init__(self):
            if fail[0]:
                raise RuntimeError("boom")
            self.registered = []
            self.closed = False
            Zeroconf.instances.append(self)

        def register_service(self, info):
            self.registered.append(info)
            if fail[0]:
                raise RuntimeError("register boom")

        def unregister_service(self, info):
            pass

        def close(self):
            self.closed = True

    mod.ServiceInfo = ServiceInfo
    mod.Zeroconf = Zeroconf
    return mod, Zeroconf


def test_l9_unstarted_publisher_stays_inert():
    from core import mdns as MDNS

    p = MDNS.Publisher()
    called = []
    p.start = lambda: called.append(1)
    assert p.republish_if_changed() is False
    assert called == [], "从未尝试启动的 publisher 不得被巡检凭空 start"


def test_l9_failed_start_retries_and_address_change_still_republishes():
    from core import mdns as MDNS

    old_zc = sys.modules.get("zeroconf")
    old_ip = MDNS.local_ip
    fail = [True]
    mod, zco_cls = _install_fake_zeroconf(fail)
    sys.modules["zeroconf"] = mod
    try:
        MDNS.local_ip = lambda: "192.168.1.50"
        p = MDNS.Publisher()
        p.start()
        assert p._zco is None, "假 Zeroconf 应失败并清理实例"
        fail[0] = False
        assert p.republish_if_changed() is True
        # 上一步失败后 lan_ip 可用 ⇒ 补偿重试一次并成功
        assert p._zco is not None and len(zco_cls.instances) >= 1

        # 已注册后：地址变化仍走 close+start
        MDNS.local_ip = lambda: "192.168.1.60"
        before = len(zco_cls.instances)
        assert p.republish_if_changed() is True
        assert len(zco_cls.instances) == before + 1
        old_inst = zco_cls.instances[before - 1]
        assert old_inst.closed is True
    finally:
        MDNS.local_ip = old_ip
        if old_zc is None:
            sys.modules.pop("zeroconf", None)
        else:
            sys.modules["zeroconf"] = old_zc


def test_l9_failed_start_not_retried_without_lan_ip():
    from core import mdns as MDNS

    old_zc = sys.modules.get("zeroconf")
    old_ip = MDNS.local_ip
    fail = [True]
    mod, zco_cls = _install_fake_zeroconf(fail)
    sys.modules["zeroconf"] = mod
    try:
        MDNS.local_ip = lambda: "192.168.1.50"
        p = MDNS.Publisher()
        p.start()
        assert p._zco is None
        MDNS.local_ip = lambda: "127.0.0.1"   # lan_ip() 折叠为空
        fail[0] = False
        assert p.republish_if_changed() is False
        assert zco_cls.instances == [], "无可路由局域网地址时不应重试广播"
    finally:
        MDNS.local_ip = old_ip
        if old_zc is None:
            sys.modules.pop("zeroconf", None)
        else:
            sys.modules["zeroconf"] = old_zc
