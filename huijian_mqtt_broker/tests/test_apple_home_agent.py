# -*- coding: utf-8 -*-
"""Apple Home 页签助手（apple_home_agent.py）的行为测试。

全部在临时目录 + 假 HA 客户端上跑；WebSocket/二维码下载用替换函数，不碰真实 HA。
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import apple_home_agent as agent_mod


COVER_ID = "cover.kai_chuang_qi_123f_0003_36"
COVER_UID = "10012250123f_5007343c0003_cover"
ENTRY_ID = "hk-entry-old"
NEW_ENTRY_ID = "hk-entry-new"


class FakeHA:
    def __init__(self, version: str = "2026.12.3") -> None:
        self.version = version
        self.runtime_entries: list[dict] = []
        self.states: dict[str, dict] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.base_url = "http://ha.local/api"
        self.token = "test-token"
        self.flow_user_response = None
        self.flow_pairing_response = None
        self.flow_result = None
        self.components = ["homekit", "cover"]
        self.flow_handlers = ["homekit"]

    def request(self, method: str, path: str, payload=None, *, timeout=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": self.version, "components": list(self.components)}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return list(self.flow_handlers)
        if method == "GET" and path == "/config/config_entries/entry":
            return list(self.runtime_entries)
        if method == "GET" and path == "/states":
            return list(self.states.values())
        if method == "POST" and path == "/config/config_entries/flow":
            return self.flow_user_response
        if method == "POST" and path.startswith("/config/config_entries/flow/"):
            if payload and "include_domains" in payload:
                return self.flow_pairing_response
            if payload == {}:
                return self.flow_result() if callable(self.flow_result) else self.flow_result
        if (
            method == "POST"
            and path.startswith("/config/config_entries/entry/")
            and path.endswith("/reload")
        ):
            return {}
        if method == "DELETE" and path.startswith("/config/config_entries/flow/"):
            return {"message": "Flow aborted"}
        raise AssertionError(f"unexpected HA request: {method} {path}")


def _notification(entry_id: str = NEW_ENTRY_ID, pin: str = "123-45-678") -> dict:
    return {
        "notification_id": entry_id,
        "title": "HomeKit Pairing",
        "message": (
            "To set up HASS Bridge in the Home App, scan the QR code or enter the following code:\n"
            f"### {pin}\n"
            f"![image](/api/homekit/pairingqr?{entry_id}-secret123)"
        ),
    }


def _state(entity_id: str, state: str, attributes: dict | None = None) -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": attributes or {}}


def build_env(tmp_path: Path, *, version: str = "2026.12.3", entries: list[dict] | None = None):
    config = tmp_path / "config"
    (config / ".storage").mkdir(parents=True)
    (config / ".HA_VERSION").write_text(version, encoding="utf-8")
    entities = [
        {
            "entity_id": COVER_ID,
            "platform": "window_controller_gateway",
            "unique_id": COVER_UID,
            "original_name": "开窗器",
            "name": None,
            "disabled_by": None,
        }
    ]
    (config / ".storage" / "core.entity_registry").write_text(
        json.dumps({"version": 1, "data": {"entities": entities}}), encoding="utf-8"
    )
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps({"version": 1, "data": {"entries": entries or []}}), encoding="utf-8"
    )
    ha = FakeHA(version)
    ha.states = {
        COVER_ID: _state(
            COVER_ID, "closed",
            {"friendly_name": "后装平开1 开窗器", "current_position": 0, "supported_features": 15},
        )
    }
    agent = agent_mod.AppleHomeAgent(config, ha=ha)
    return agent, ha, config


def _existing_entry() -> dict:
    return {
        "entry_id": ENTRY_ID,
        "domain": "homekit",
        "title": "HASS Bridge:21064",
        "source": "user",
        "data": {
            "name": "HASS Bridge",
            "port": 21064,
            "filter": {"include_domains": ["cover"]},
        },
        "options": {},
    }


def test_parse_homekit_pairing_and_domain_schema():
    parsed = agent_mod.parse_homekit_pairing(_notification())
    assert parsed == {
        "pin": "123-45-678",
        "qr_path": f"/api/homekit/pairingqr?{NEW_ENTRY_ID}-secret123",
    }
    schema = [{
        "type": "multi_select", "name": "include_domains", "required": True,
        "default": ["cover", "light"],
        "options": {"cover": "Cover", "light": "Light", "switch": "Switch"},
    }]
    options, default = agent_mod._extract_domains(schema)
    assert [item["value"] for item in options] == ["cover", "light", "switch"]
    assert options[0]["label"].startswith("开窗器")
    assert default == ["cover", "light"]
    assert agent_mod.websocket_path("http://supervisor/core/api") == "/core/websocket"
    assert agent_mod.websocket_path("http://192.168.1.91:8123/api") == "/api/websocket"
    assert agent_mod.websocket_path("http://huijian.example/api") == "/api/websocket"


def test_status_reads_existing_bridge_with_cover_and_pairing(tmp_path):
    agent, ha, _config = build_env(tmp_path, entries=[_existing_entry()])
    ha.runtime_entries = [{
        "entry_id": ENTRY_ID, "domain": "homekit", "title": "HASS Bridge:21064", "state": "loaded",
    }]
    agent._notifications = lambda: [_notification(ENTRY_ID)]
    agent._fetch_qr_data_url = lambda path: "data:image/svg+xml;base64,AAAA"
    status = agent.status()
    assert status["ok"] is True and status["homekit_available"] is True
    assert [e["entry_id"] for e in status["entries"]] == [ENTRY_ID]
    entry = status["entries"][0]
    assert entry["name"] == "HASS Bridge"
    assert entry["port"] == 21064
    assert entry["state"] == "loaded"
    assert entry["include_domains"] == ["cover"]
    assert entry["covers_included"] is True
    assert entry["pairing"]["pin"] == "123-45-678"
    assert entry["pairing"]["qr_data_url"].startswith("data:image/svg+xml;base64,")
    assert entry["pairing"]["qr_available"] is True
    # 后端已拿到 data URL 时，不把配对密钥路径额外暴露给页面。
    assert "qr_path" not in entry["pairing"]


def test_start_flow_recommends_cover_and_cancel(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.flow_user_response = {
        "type": "form", "flow_id": "flow-hk-1", "step_id": "user", "errors": {},
        "data_schema": [{
            "type": "multi_select", "name": "include_domains", "required": True,
            "default": [], "options": {"cover": "Cover", "light": "Light"},
        }],
    }
    started = agent.start_flow()
    assert started["flow_id"] == "flow-hk-1"
    assert started["recommended"] == ["cover"]
    assert [item["value"] for item in started["options"]] == ["cover", "light"]
    assert agent.cancel_flow("flow-hk-1") == {"ok": True, "cancelled": True}


def test_create_bridge_auto_pairing_step_reads_qr_and_pin(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.flow_user_response = {
        "type": "form", "flow_id": "flow-hk-2", "step_id": "user", "errors": {},
        "data_schema": [{
            "type": "multi_select", "name": "include_domains", "required": True,
            "default": [], "options": {"cover": "Cover", "light": "Light"},
        }],
    }
    ha.flow_pairing_response = {
        "type": "form", "flow_id": "flow-hk-2", "step_id": "pairing", "errors": {},
        "description_placeholders": {"name": "HASS Bridge Y5"},
    }
    new_entry = {
        "entry_id": NEW_ENTRY_ID, "domain": "homekit",
        "title": "HASS Bridge Y5:21065",
        "data": {"name": "HASS Bridge Y5", "port": 21065,
                 "filter": {"include_domains": ["cover"]}},
        "options": {},
    }

    def flow_result():
        # 第二次（pairing）提交才创建条目
        config_file = Path(_config) / ".storage" / "core.config_entries"
        data = json.loads(config_file.read_text(encoding="utf-8"))
        data["data"]["entries"].append(new_entry)
        config_file.write_text(json.dumps(data), encoding="utf-8")
        ha.runtime_entries.append({
            "entry_id": NEW_ENTRY_ID, "domain": "homekit",
            "title": new_entry["title"], "state": "loaded",
        })
        return {"type": "create_entry", "title": new_entry["title"],
                "result": {"entry_id": NEW_ENTRY_ID, "title": new_entry["title"]}}

    ha.flow_result = None
    ha.flow_result = flow_result  # type: ignore[assignment]
    agent._notifications = lambda: [_notification(NEW_ENTRY_ID)]
    agent._fetch_qr_data_url = lambda path: "data:image/svg+xml;base64,BBBB"
    created = agent.create_bridge("flow-hk-2", ["cover"])
    assert created["created"] is True
    assert created["entry"]["entry_id"] == NEW_ENTRY_ID
    assert created["entry"]["covers_included"] is True
    assert created["pairing"]["pin"] == "123-45-678"
    assert created["pairing"]["qr_available"] is True
    # 两个 flow 步骤都被调用：include_domains → pairing 空表单
    flow_calls = [c for c in ha.calls if c[1] == "/config/config_entries/flow/flow-hk-2"]
    assert flow_calls[0][2] == {"include_domains": ["cover"]}
    assert flow_calls[1][2] == {}


def test_create_bridge_validates_domains_and_reload_pairing(tmp_path):
    agent, ha, _config = build_env(tmp_path, entries=[_existing_entry()])
    ha.runtime_entries = [{
        "entry_id": ENTRY_ID, "domain": "homekit", "title": "HASS Bridge:21064", "state": "loaded",
    }]
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.create_bridge("flow-x", [])
    assert excinfo.value.code == "domains_required"
    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.create_bridge("flow-x", ["bad domain!"])
    assert excinfo2.value.code == "domains_invalid"

    agent._notifications = lambda: [_notification(ENTRY_ID)]
    agent._fetch_qr_data_url = lambda path: "data:image/svg+xml;base64,CCCC"
    refreshed = agent.refresh_pairing(ENTRY_ID, True)
    assert refreshed["ok"] is True and refreshed["reloaded"] is True
    assert refreshed["pairing"]["pin"] == "123-45-678"
    assert ha.calls[-1] == (
        "POST",
        f"/config/config_entries/entry/{ENTRY_ID}/reload",
        {},
    )


def test_options_flow_normalises_and_auto_completes(tmp_path, monkeypatch):
    agent, ha, _config = build_env(tmp_path, entries=[_existing_entry()])
    monkeypatch.setattr(
        agent_mod, "ws_command", lambda *args, **kwargs: [{"type": "device_trigger"}]
    )
    ha.runtime_entries = [{
        "entry_id": ENTRY_ID, "domain": "homekit", "title": "HASS Bridge:21064", "state": "loaded",
    }]
    original = ha.request
    calls = []
    option_calls = []

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "POST" and path == "/config/config_entries/options/flow":
            assert payload == {"handler": ENTRY_ID}
            return {
                "type": "form", "flow_id": "opt-1", "step_id": "init", "errors": {},
                "data_schema": [
                    {"type": "select", "name": "mode", "required": True, "default": "bridge",
                     "options": [["bridge", "bridge"], ["accessory", "accessory"]]},
                    {"type": "select", "name": "include_exclude_mode", "required": True,
                     "default": "include",
                     "options": [["exclude", "exclude"], ["include", "include"]]},
                    {"type": "multi_select", "name": "domains", "required": True,
                     "default": ["cover", "light"],
                     "options": {"cover": "Cover", "light": "Light", "switch": "Switch"}},
                ],
            }
        if method == "POST" and path == "/config/config_entries/options/flow/opt-1":
            option_calls.append(payload)
            if (payload or {}).get("entities") == ["cover.b"]:
                return {
                    "type": "form", "flow_id": "opt-1", "step_id": "bridged_device_triggers",
                    "data_schema": [{
                        "name": "devices", "optional": True, "default": ["dev-1"],
                        "type": "multi_select", "options": {"dev-1": "Device 1"},
                    }],
                }
            if payload == {"devices": ["dev-1"]}:
                return {"type": "create_entry", "title": ""}
            if "entities" not in (payload or {}):
                return {
                    "type": "form", "flow_id": "opt-1", "step_id": "include",
                    "data_schema": [{
                        "selector": {"entity": {
                            "multiple": True, "include_entities": ["cover.a", "cover.b"],
                        }},
                        "name": "entities", "required": False, "optional": True,
                        "default": ["cover.a"],
                    }],
                }
        if method == "GET" and path == "/config/config_entries/options/flow/opt-1":
            pass
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    started = agent.start_options(ENTRY_ID)
    assert started["step_id"] == "init"
    assert [field["name"] for field in started["fields"]] == [
        "mode", "include_exclude_mode", "domains",
    ]
    domains_field = started["fields"][2]
    assert domains_field["type"] == "multi_select"
    assert domains_field["default"] == ["cover", "light"]

    next_step = agent.advance_options(
        ENTRY_ID, "opt-1", "init",
        {"mode": "bridge", "include_exclude_mode": "include", "domains": ["cover"]},
    )
    assert next_step["step_id"] == "include"
    entity_field = next_step["fields"][0]
    assert entity_field["type"] == "entity" and entity_field["multiple"] is True
    assert entity_field["options"] == [
        {"value": "cover.a", "label": "cover.a"},
        {"value": "cover.b", "label": "cover.b"},
    ]

    next_step2 = agent.advance_options(
        ENTRY_ID, "opt-1", "include", {"entities": ["cover.b"]}
    )
    assert next_step2["step_id"] == "bridged_device_triggers"
    assert next_step2["fields"][0]["name"] == "devices"
    done = agent.advance_options(
        ENTRY_ID, "opt-1", "bridged_device_triggers", {"devices": ["dev-1"]}
    )
    assert done["done"] is True
    assert option_calls == [
        {"mode": "bridge", "include_exclude_mode": "include", "domains": ["cover"]},
        {"entities": ["cover.b"]},
        {"devices": ["dev-1"]},
    ]


def test_rename_unpair_delete_bridge(tmp_path, monkeypatch):
    agent, ha, config = build_env(tmp_path, entries=[_existing_entry()])
    ha.runtime_entries = [{
        "entry_id": ENTRY_ID, "domain": "homekit", "title": "HASS Bridge:21064", "state": "loaded",
    }]
    (config / ".storage" / "core.device_registry").write_text(
        json.dumps({"version": 1, "data": {"devices": [{
            "id": "dev-bridge-1",
            "identifiers": [["homekit", ENTRY_ID, "homekit.bridge"]],
        }]}}),
        encoding="utf-8",
    )
    ws_calls = []

    def fake_ws(base, token, command, timeout=10):
        ws_calls.append(command)
        if command["type"] == "persistent_notification/get":
            return []
        assert command["type"] == "config_entries/update"
        entry_path = config / ".storage" / "core.config_entries"
        data = json.loads(entry_path.read_text(encoding="utf-8"))
        data["data"]["entries"][0]["title"] = command["title"]
        entry_path.write_text(json.dumps(data), encoding="utf-8")
        ha.runtime_entries[0]["title"] = command["title"]
        return {"require_restart": False}

    monkeypatch.setattr(agent_mod, "ws_command", fake_ws)
    renamed = agent.rename_bridge(ENTRY_ID, "我的 Apple 桥")
    assert renamed["title"] == "我的 Apple 桥:21064"
    assert ws_calls[0]["title"] == "我的 Apple 桥:21064"
    assert agent.status()["entries"][0]["title"] == "我的 Apple 桥:21064"

    original = ha.request
    unpair_calls = []
    delete_calls = []

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/services/homekit/unpair":
            unpair_calls.append(payload)
            return []
        if method == "DELETE" and path == f"/config/config_entries/entry/{ENTRY_ID}":
            delete_calls.append(path)
            return {"message": "Entry deleted"}
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    agent._notifications = lambda: []
    unpair = agent.unpair_bridge(ENTRY_ID)
    assert unpair["unpair_requested"] is True
    assert unpair_calls == [{"device_id": ["dev-bridge-1"]}]
    deleted = agent.delete_bridge(ENTRY_ID)
    assert deleted["deleted"] is True
    assert delete_calls == [f"/config/config_entries/entry/{ENTRY_ID}"]


def test_http_health_and_post_requires_ui_header(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.flow_user_response = {
        "type": "form", "flow_id": "flow-http", "step_id": "user", "errors": {},
        "data_schema": [{"type": "multi_select", "name": "include_domains",
                         "default": [], "options": {"cover": "Cover"}}],
    }
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:
            assert json.loads(resp.read())["service"] == "apple-home-agent"
        req = urllib.request.Request(
            base + "/integration/flow/start", data=b"{}", method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=5)
        assert excinfo.value.code == 403
        req.add_header("X-Huijian-UI", "1")
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read())
        assert payload["flow_id"] == "flow-http"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_homekit_available_uses_config_flow_when_component_not_loaded(tmp_path):
    """删掉桥后 HomeKit 组件未加载，但内置 config flow 仍可重新创建桥。

    旧逻辑只看 /config.components（仅列已加载集成），会报“HomeKit 不可用”，
    把唯一可行的创建入口也锁死（鸡生蛋问题）。
    """
    agent, ha, _config = build_env(tmp_path, entries=[])
    ha.components = ["cover", "light"]  # 没有已加载的 homekit 实例
    ha.flow_handlers = ["homekit"]
    status = agent.status()
    assert status["homekit_available"] is True
    assert status["entries"] == []

    # 真正不可配置时仍应报不可用，而不是为了放行一味返回 True。
    ha.flow_handlers = ["cover"]
    assert agent.status()["homekit_available"] is False


def test_wait_for_entry_reload_waits_until_modified_and_loaded(tmp_path, monkeypatch):
    """选项保存后必须等 HA config entry 真正重载完，不能立刻返回旧状态。"""
    agent, ha, _config = build_env(tmp_path, entries=[_existing_entry()])
    ha.runtime_entries = [{
        "entry_id": ENTRY_ID, "domain": "homekit", "title": "HASS Bridge:21064",
        "state": "loaded", "modified_at": 12345,
    }]
    entry = next(e for e in agent._homekit_entries() if e["entry_id"] == ENTRY_ID)
    assert entry["modified_at"] == 12345

    monkeypatch.setattr(agent_mod.time, "sleep", lambda _seconds: None)
    sequence = [
        [{"entry_id": ENTRY_ID, "state": "unloading", "modified_at": 100.0}],
        [{"entry_id": ENTRY_ID, "state": "unloading", "modified_at": 100.0}],
        [{"entry_id": ENTRY_ID, "state": "loaded", "modified_at": 101.0}],
    ]
    calls = []
    def fake_entries():
        calls.append(1)
        return sequence.pop(0) if sequence else sequence[-1]
    monkeypatch.setattr(agent, "_homekit_entries", fake_entries)
    assert agent._wait_for_entry_reload(ENTRY_ID, 100.0, timeout=5.0) is True
    assert len(calls) == 3


def test_prune_invalid_trigger_defaults_drops_devices_without_triggers(tmp_path, monkeypatch):
    """被误选进 devices 的无触发器设备（现场为 3 个华为灯）必须取消勾选。

    HA 的 bridged_device_triggers 不是产品桥接选择；无触发器的设备被选中
    只会生成只有 AccessoryInformation 的空配件，Apple 家庭显示类型不对。
    """
    agent, ha, _config = build_env(tmp_path, entries=[_existing_entry()])
    fields = agent_mod._normalise_options([
        {
            "name": "devices", "optional": True,
            "default": ["light-dev", "button-dev"],
            "selector": {"select": {
                "multiple": True,
                "options": {"light-dev": "3d 打印 灯膜", "button-dev": "客厅按钮"},
            }},
        }
    ])
    calls = []
    def fake_ws(base, token, payload, *, timeout=None):
        calls.append(payload)
        return [] if payload.get("device_id") == "light-dev" else [{"type": "device_trigger"}]
    monkeypatch.setattr(agent_mod, "ws_command", fake_ws)
    removed = agent._prune_invalid_trigger_defaults("bridged_device_triggers", fields)
    assert removed == ["3d 打印 灯膜"]
    assert fields[0]["default"] == ["button-dev"]
    assert [c["device_id"] for c in calls] == ["light-dev", "button-dev"]

    # 探测失败时原样保留，不能把用户已有的设备触发器配置清掉。
    def broken_ws(*args, **kwargs):
        raise agent_mod.AgentError("unavailable", 502, "ws_unavailable")
    monkeypatch.setattr(agent_mod, "ws_command", broken_ws)
    fields2 = agent_mod._normalise_options([
        {"name": "devices", "optional": True, "default": ["x"],
         "selector": {"select": {"multiple": True, "options": {"x": "X"}}}}
    ])
    assert agent._prune_invalid_trigger_defaults("bridged_device_triggers", fields2) == []
    assert fields2[0]["default"] == ["x"]


def test_options_form_payload_enriches_entity_labels_with_friendly_names(tmp_path):
    agent, ha, config = build_env(tmp_path, entries=[_existing_entry()])
    storage = config / ".storage"
    (storage / "core.entity_registry").write_text(json.dumps({
        "version": 1,
        "data": {"entities": [
            {"entity_id": "light.she_deng", "device_id": "dev-light", "area_id": None},
        ]},
    }, ensure_ascii=False), encoding="utf-8")
    (storage / "core.device_registry").write_text(json.dumps({
        "version": 1,
        "data": {"devices": [
            {"id": "dev-light", "name": "客厅射灯设备", "area_id": "area-living"},
        ]},
    }, ensure_ascii=False), encoding="utf-8")
    (storage / "core.area_registry").write_text(json.dumps({
        "version": 1,
        "data": {"areas": [{"id": "area-living", "name": "客厅"}]},
    }, ensure_ascii=False), encoding="utf-8")
    ha.states = {
        "light.she_deng": {
            "entity_id": "light.she_deng", "state": "on",
            "attributes": {"friendly_name": "客厅 射灯"},
        }
    }
    payload = agent._options_form_payload(
        {
            "type": "form", "flow_id": "opt-1", "step_id": "include",
            "data_schema": [{
                "name": "entities", "optional": True,
                "selector": {"entity": {
                    "multiple": True,
                    "include_entities": ["light.she_deng", "light.unknown"],
                }},
            }],
        },
        ENTRY_ID, "opt-1",
    )
    options = payload["fields"][0]["options"]
    assert options[0]["label"] == "客厅 射灯 (light.she_deng)"
    assert options[0]["friendly_name"] == "客厅 射灯"
    assert options[0]["area_name"] == "客厅"
    assert options[0]["device_name"] == "客厅射灯设备"
    assert options[1]["label"] == "light.unknown"


def test_options_flow_prunes_linus_dashboard_aggregate_entities(tmp_path):
    agent, ha, config = build_env(tmp_path, entries=[_existing_entry()])
    (config / ".storage" / "core.entity_registry").write_text(json.dumps({
        "version": 1,
        "data": {"entities": [
            {"entity_id": "climate.linus_dashboard_all_climates_area_ban_gong_shi",
             "platform": "linus_dashboard", "original_name": "All Thermostats",
             "unique_id": "linus_dashboard_all_climates_area_ban_gong_shi"},
            {"entity_id": "climate.xiaomi_mc9_aeaf_air_conditioner",
             "platform": "xiaomi_miot", "original_name": "Air Conditioner",
             "unique_id": "real-ac"},
        ]},
    }, ensure_ascii=False), encoding="utf-8")
    ha.states = {
        "climate.linus_dashboard_all_climates_area_ban_gong_shi": {
            "entity_id": "climate.linus_dashboard_all_climates_area_ban_gong_shi",
            "state": "heat", "attributes": {"friendly_name": "办公室 All Thermostats"},
        },
        "climate.xiaomi_mc9_aeaf_air_conditioner": {
            "entity_id": "climate.xiaomi_mc9_aeaf_air_conditioner",
            "state": "heat", "attributes": {"friendly_name": "办公室空调 Air Conditioner"},
        },
    }
    payload = agent._options_form_payload(
        {
            "type": "form", "flow_id": "opt-1", "step_id": "include",
            "data_schema": [{
                "name": "entities", "optional": True,
                "default": [
                    "climate.linus_dashboard_all_climates_area_ban_gong_shi",
                    "climate.xiaomi_mc9_aeaf_air_conditioner",
                ],
                "selector": {"entity": {
                    "multiple": True,
                    "include_entities": [
                        "climate.linus_dashboard_all_climates_area_ban_gong_shi",
                        "climate.xiaomi_mc9_aeaf_air_conditioner",
                    ],
                }},
            }],
        },
        ENTRY_ID, "opt-1",
    )
    field = payload["fields"][0]
    assert payload["removed_aggregate_entities"] == ["办公室 All Thermostats"]
    assert field["default"] == ["climate.xiaomi_mc9_aeaf_air_conditioner"]
    assert [item["value"] for item in field["options"]] == [
        "climate.xiaomi_mc9_aeaf_air_conditioner"
    ]


def test_create_bridge_failure_aborts_started_flow(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.flow_user_response = {
        "type": "form", "flow_id": "flow-fail", "step_id": "user", "errors": {},
        "data_schema": [{
            "type": "multi_select", "name": "include_domains", "required": True,
            "default": [], "options": {"cover": "Cover"},
        }],
    }
    ha.flow_pairing_response = {
        "type": "form", "flow_id": "flow-fail", "step_id": "pairing",
        "errors": {"base": "invalid"},
    }
    with pytest.raises(agent_mod.AgentError):
        agent.create_bridge("flow-fail", ["cover"])
    assert any(
        method == "DELETE" and path == "/config/config_entries/flow/flow-fail"
        for method, path, _payload in ha.calls
    ), "create_bridge 失败后没有回收已启动的 HA flow"
