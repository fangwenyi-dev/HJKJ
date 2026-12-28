# -*- coding: utf-8 -*-
"""涂鸦 / 智能生活页签助手（tuya_cloud_agent.py）的行为测试。

全部在临时目录 + 假 HA 客户端上跑，不碰真实 HA 配置，也不调涂鸦云。
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import tuya_cloud_agent as agent_mod


ENTRY_ID = "entry-tuya-1"
SECRET_API_KEY = "sk-AY-super-secret-api-key"
SECRET_DEVICE_SECRET = "super-secret-device-secret"
COVER_ID = "cover.kai_chuang_qi_123f_0003_36"
COVER_UID = "10012250123f_5007343c0003_cover"


class FakeHA:
    def __init__(self) -> None:
        self.version = "2026.10.3"
        self.states: dict[str, dict] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.fail_states = False
        self.flow_handlers = ["tuya_cloud_ha_bridge"]
        self.flows: dict[str, dict] = {}

    def request(self, method: str, path: str, payload=None, *, timeout=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": self.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return list(self.flow_handlers)
        if method == "GET" and path == "/states":
            if self.fail_states:
                raise agent_mod.AgentError("HA 状态接口暂不可用", 502, "ha_api_error")
            return list(self.states.values())
        if method == "GET" and path.startswith("/config/config_entries/flow/"):
            flow_id = path.rsplit("/", 1)[-1]
            flow = self.flows.get(flow_id)
            if flow is None:
                raise agent_mod.AgentError(
                    f"HA API GET {path} 失败（HTTP 404）：Invalid flow specified",
                    502,
                    "ha_api_error",
                )
            return flow
        if method == "DELETE" and path.startswith("/config/config_entries/flow/"):
            flow_id = path.rsplit("/", 1)[-1]
            if self.flows.pop(flow_id, None) is None:
                raise agent_mod.AgentError(
                    f"HA API DELETE {path} 失败（HTTP 404）：Invalid flow specified",
                    502,
                    "ha_api_error",
                )
            return {"message": "Flow aborted"}
        raise AssertionError(f"unexpected HA request: {method} {path}")


def _state(entity_id: str, state: str, attributes: dict | None = None) -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": attributes or {}}


def build_env(
    tmp_path: Path,
    *,
    version: str = "2026.10.3",
    installed: bool = True,
    data_dir: Path | None = None,
):
    config = tmp_path / "config"
    (config / ".storage").mkdir(parents=True)
    (config / ".HA_VERSION").write_text(version, encoding="utf-8")
    if installed:
        (config / "custom_components" / "tuya_cloud_ha_bridge").mkdir(parents=True)
        (config / "custom_components" / "tuya_cloud_ha_bridge" / "manifest.json").write_text(
            json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
        )

    entities = [
        {
            "entity_id": COVER_ID,
            "platform": "window_controller_gateway",
            "unique_id": COVER_UID,
            "original_name": "开窗器",
            "name": None,
            "disabled_by": None,
        },
        {
            "entity_id": "cover.shu_fang_second",
            "platform": "window_controller_gateway",
            "unique_id": "1234abcd_500534380259_cover",
            "original_name": "开窗器",
            "name": None,
            "disabled_by": None,
        },
        {
            # 名字里带「开窗器」但平台不对，必须被排除（不靠名字识别）
            "entity_id": "cover.fake_open_er",
            "platform": "linus_dashboard",
            "unique_id": "linus_open_er_cover",
            "original_name": "开窗器",
            "name": "开窗器",
            "disabled_by": None,
        },
        {
            "entity_id": "cover.disabled_opener",
            "platform": "window_controller_gateway",
            "unique_id": "9999_8888_cover",
            "original_name": "停用的开窗器",
            "name": None,
            "disabled_by": "user",
        },
        {
            # 与第一台同设备的「内倒」按钮：用于识别 tilt_capable
            "entity_id": "button.test_tilt",
            "platform": "window_controller_gateway",
            "unique_id": "10012250123f_5007343c0003_a",
            "original_name": "内倒",
            "name": None,
            "disabled_by": None,
        },
    ]
    (config / ".storage" / "core.entity_registry").write_text(
        json.dumps({"version": 1, "data": {"entities": entities}}), encoding="utf-8"
    )
    (config / ".storage" / "core.config_entries").write_text(
        json.dumps(
            {
                "version": 1,
                "data": {
                    "entries": [
                        {
                            "entry_id": ENTRY_ID,
                            "domain": "tuya_cloud_ha_bridge",
                            "title": "涂鸦虚拟网关",
                            "data": {
                                "product_id": "p123",
                                "device_id": "d123",
                                "device_secret": SECRET_DEVICE_SECRET,
                                "api_key": SECRET_API_KEY,
                                "device_name": "慧尖虚拟网关",
                                "qr_code_data": "qr-secret",
                            },
                            "disabled_by": None,
                        },
                        {
                            "entry_id": "entry-other",
                            "domain": "oneconnect_bridge",
                            "title": "别的集成",
                            "data": {"serial": "X"},
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    ha = FakeHA()
    ha.version = version
    ha.states = {
        COVER_ID: _state(
            COVER_ID, "closed",
            {"friendly_name": "后装平开1 开窗器", "current_position": 0, "supported_features": 15},
        ),
        "cover.shu_fang_second": _state(
            "cover.shu_fang_second", "open",
            {"friendly_name": "书房 开窗器", "current_position": 50, "supported_features": 15},
        ),
        "button.test_tilt": _state("button.test_tilt", "unknown"),
    }
    agent = agent_mod.TuyaCloudAgent(config, ha=ha, vendor_dir=None, data_dir=data_dir)
    return agent, ha, config


def test_status_detects_bridge_entries_and_never_leaks_secrets(tmp_path):
    agent, _ha, _config = build_env(tmp_path)
    status = agent.status()
    assert status["ok"] is True
    assert status["ha_version_ok"] is True
    assert status["min_ha_version"] == "2026.3.0"
    bridge = status["bridge"]
    assert bridge["installed"] is True
    assert bridge["version"] == "1.1.2"
    assert bridge["entries"] == [
        {
            "entry_id": ENTRY_ID,
            "title": "涂鸦虚拟网关",
            "gateway_name": "慧尖虚拟网关",
            "disabled": False,
        }
    ]
    blob = json.dumps(status, ensure_ascii=False)
    for secret in (SECRET_API_KEY, SECRET_DEVICE_SECRET, "qr-secret", "d123", "p123"):
        assert secret not in blob, f"status 不应泄露 config_entry.data 字段：{secret}"


def test_status_version_gate_and_missing_install(tmp_path):
    agent, _ha, _config = build_env(tmp_path, version="2026.2.9", installed=False)
    status = agent.status()
    assert status["ha_version_ok"] is False
    assert status["bridge"]["installed"] is False
    assert status["bridge"]["version"] is None

    agent, _ha, _config = build_env(tmp_path / "ok", version="2026.3.0", installed=True)
    assert agent.status()["ha_version_ok"] is True


def test_openers_detects_only_huijian_covers(tmp_path):
    agent, _ha, _config = build_env(tmp_path)
    data = agent.openers()
    assert data["ok"] is True
    assert data["total"] == 2
    items = {item["entity_id"]: item for item in data["items"]}
    assert set(items) == {COVER_ID, "cover.shu_fang_second"}
    first = items[COVER_ID]
    assert first["name"] == "后装平开1 开窗器"
    assert first["position"] == 0
    assert first["can_position"] is True
    assert first["tilt_capable"] is True
    assert first["gateway_sn"] == "10012250123f"
    assert first["device_sn"] == "5007343c0003"
    second = items["cover.shu_fang_second"]
    assert second["state"] == "open"
    assert second["position"] == 50
    assert second["tilt_capable"] is False


def test_openers_reports_ha_api_error_but_still_lists_entities(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    ha.fail_states = True
    data = agent.openers()
    assert data["total"] == 2
    assert data["ha_api_ok"] is False
    assert "HA 状态接口暂不可用" in data["ha_api_error"]
    assert all(item["state"] == "unknown" for item in data["items"])


def test_status_reports_missing_registry_without_raising(tmp_path):
    agent, _ha, config = build_env(tmp_path)
    (config / ".storage" / "core.entity_registry").unlink()
    status = agent.status()
    assert status["ok"] is True
    assert "core.entity_registry" in status["registry_error"]
    assert agent.openers()["total"] == 0


def test_sync_bridge_updates_patch_and_preserves_tuya_storage(tmp_path):
    """Tuya 页也应能在 Web 内同步内置补丁；同步不能动涂鸦凭据/绑定存储。"""
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor
    store = config / ".storage" / "tuya_cloud_ha_bridge"
    store.mkdir(parents=True)
    credential = store / "credentials.json"
    credential.write_text('{"api_key":"keep-me"}', encoding="utf-8")

    before = agent.status()["bridge"]
    assert before["installed"] is True
    assert before["update_available"] is True

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(False)
    assert excinfo.value.code == "confirm_required"

    result = agent.sync_bridge(True)
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    assert result["ok"] is True
    assert result["changed"] is True
    assert result["verified"] is True
    assert result["restart_required"] is True
    assert (target / "hello.py").read_text(encoding="utf-8") == "# patched\n"
    assert Path(result["backup"]).is_dir()
    assert (Path(result["backup"]) / "manifest.json").is_file()
    assert credential.read_text(encoding="utf-8") == '{"api_key":"keep-me"}'

    # HA 启动后 Tuya 集成会把云端规则缓存写进 rules/rules.json；
    # 这不是补丁代码，不能导致同步成功后仍提示版本/补丁不同。
    rules_dir = target / "rules"
    rules_dir.mkdir(exist_ok=True)
    (rules_dir / "rules.json").write_text('{"rule_version":7}', encoding="utf-8")

    after = agent.status()["bridge"]
    assert after["update_available"] is False
    again = agent.sync_bridge(True)
    assert again["changed"] is False
    assert again["restart_required"] is False


def test_install_bridge_requires_confirmation_and_never_overwrites(tmp_path):
    agent, _ha, config = build_env(tmp_path, installed=False)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("# vendor\n", encoding="utf-8")
    (vendor / "__pycache__").mkdir()
    (vendor / "__pycache__" / "x.pyc").write_bytes(b"cache")
    agent.vendor_dir = vendor

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(False)
    assert excinfo.value.code == "confirm_required"

    result = agent.install_bridge(True)
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    assert result["ok"] is True
    assert result["version"] == "1.1.2"
    assert result["restart_required"] is True
    assert (target / "hello.py").is_file()
    assert (target / "manifest.json").is_file()
    assert not (target / "__pycache__").exists()

    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.install_bridge(True)
    assert excinfo2.value.code == "already_installed"


def test_install_bridge_requires_vendor_and_supported_ha(tmp_path):
    agent, _ha, _config = build_env(tmp_path, installed=False)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "vendor_missing"

    agent, _ha, _config = build_env(tmp_path / "old", version="2026.2.9", installed=False)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "ha_version_too_old"


def _drop_tuya_entries(config: Path) -> Path:
    path = config / ".storage" / "core.config_entries"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["data"]["entries"] = [
        e for e in data["data"]["entries"] if e.get("domain") != "tuya_cloud_ha_bridge"
    ]
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_tuya_flow_wizard_submits_api_key_shows_qr_and_confirms_bind(tmp_path):
    """Web 向导：start → API Key → bind_gateway(带二维码) → confirm 创建条目。"""
    agent, ha, config = build_env(tmp_path)
    entries_path = _drop_tuya_entries(config)
    calls = []
    flow_state = {"step": "user"}

    bind_form = {
        "type": "form", "flow_id": "flow-tuya-1", "handler": "tuya_cloud_ha_bridge",
        "step_id": "bind_gateway", "errors": {},
        "data_schema": [{
            "type": "qr_code", "name": "qr_code", "optional": True,
            "selector": {"qr_code": {"data": "https://tuya.example/bind/abc"}},
        }],
        "description_placeholders": {
            "device_id": "gw-123", "device_name": "慧尖虚拟网关",
        },
    }

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": ha.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return ["tuya_cloud_ha_bridge"]
        if method == "POST" and path == "/config/config_entries/flow":
            flow_state["step"] = "user"
            return {
                "type": "form", "flow_id": "flow-tuya-1", "handler": "tuya_cloud_ha_bridge",
                "step_id": "user", "errors": {},
                "data_schema": [{"type": "string", "name": "api_key", "required": True}],
                "description_placeholders": {"guide_url": "https://tuya.ai"},
            }
        if method == "GET" and path == "/config/config_entries/flow/flow-tuya-1":
            if flow_state["step"] == "bind_gateway":
                return bind_form
            return {
                "type": "form", "flow_id": "flow-tuya-1", "handler": "tuya_cloud_ha_bridge",
                "step_id": "user", "errors": {},
                "data_schema": [{"type": "string", "name": "api_key", "required": True}],
                "description_placeholders": {"guide_url": "https://tuya.ai"},
            }
        if method == "POST" and path == "/config/config_entries/flow/flow-tuya-1":
            if "api_key" in (payload or {}):
                flow_state["step"] = "bind_gateway"
                return bind_form
            # 空 user_input = 用户已扫码并点“提交绑定”
            current = json.loads(entries_path.read_text(encoding="utf-8"))
            current["data"]["entries"].append({
                "entry_id": "entry-new-tuya", "domain": "tuya_cloud_ha_bridge",
                "title": "慧尖虚拟网关", "data": {"device_name": "慧尖虚拟网关"},
            })
            entries_path.write_text(json.dumps(current), encoding="utf-8")
            return {"type": "abort", "reason": "reconfigure_successful"}
        raise AssertionError(f"unexpected HA request: {method} {path}")

    agent.ha.request = fake_request
    started = agent.start_tuya_integration()
    assert started["flow_id"] == "flow-tuya-1"
    assert started["step"] == "api_key"

    step2 = agent.submit_tuya_api_key("flow-tuya-1", "  sk-AY-test-key  ")
    assert step2["step"] == "bind_gateway"
    assert step2["qr_code"] == "https://tuya.example/bind/abc"
    assert step2["qr_available"] is True
    assert step2["placeholders"]["device_name"] == "慧尖虚拟网关"
    key_call = [
        c for c in calls
        if c[0] == "POST" and c[1] == "/config/config_entries/flow/flow-tuya-1"
    ][0]
    assert key_call[2] == {"api_key": "sk-AY-test-key"}

    # 第一次响应在到达前端前丢失：重试时不能再次提交 api_key（HA 的
    # bind_gateway 步不接受它），应读取当前 flow 并直接返回二维码。
    resumed = agent.submit_tuya_api_key("flow-tuya-1", "sk-AY-test-key")
    assert resumed["step"] == "bind_gateway"
    assert resumed["qr_code"] == "https://tuya.example/bind/abc"
    assert resumed.get("resumed") is True
    post_payloads = [
        c[2] for c in calls
        if c[0] == "POST" and c[1] == "/config/config_entries/flow/flow-tuya-1"
    ]
    assert post_payloads == [{"api_key": "sk-AY-test-key"}]

    done = agent.confirm_tuya_bind("flow-tuya-1")
    assert done["created"] is True
    assert done["entry_id"] == "entry-new-tuya"
    assert done["title"] == "慧尖虚拟网关"
    confirm_call = [c for c in calls if c[1] == "/config/config_entries/flow/flow-tuya-1"][-1]
    assert confirm_call[2] == {}
    # 响应数据不回传 API Key
    for payload in (started, step2, done):
        assert "sk-AY-test-key" not in json.dumps(payload, ensure_ascii=False)


def test_tuya_flow_errors_cancel_and_qr_shapes(tmp_path):
    # 已有条目：start 直接拒绝
    agent, ha, config = build_env(tmp_path)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_tuya_integration()
    assert excinfo.value.code == "already_configured"

    # 空 API Key / 错误表单 / cancel（不触发真实网络）
    agent, ha, config = build_env(tmp_path / "b")
    _drop_tuya_entries(config)
    calls = []

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": ha.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return ["tuya_cloud_ha_bridge"]
        if method == "GET" and path == "/config/config_entries/flow/flow-2":
            return {
                "type": "form", "flow_id": "flow-2", "step_id": "user",
                "data_schema": [{"type": "string", "name": "api_key", "required": True}],
            }
        if method == "DELETE":
            return {"message": "Flow aborted"}
        if method == "POST" and path == "/config/config_entries/flow":
            return {"type": "form", "flow_id": "flow-2", "step_id": "user", "data_schema": []}
        if method == "POST" and path == "/config/config_entries/flow/flow-2":
            return {"type": "form", "flow_id": "flow-2", "step_id": "user",
                    "errors": {"base": ["unsupported_region"]}}
        raise AssertionError(f"unexpected HA request: {method} {path}")

    agent.ha.request = fake_request
    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.submit_tuya_api_key("flow-2", "   ")
    assert excinfo2.value.code == "api_key_required"
    with pytest.raises(agent_mod.AgentError) as excinfo3:
        agent.submit_tuya_api_key("flow-2", "sk-AY-bad")
    assert excinfo3.value.code == "integration_flow_invalid"
    assert "区域" in excinfo3.value.message
    assert agent.cancel_tuya_flow("flow-2") == {
        "ok": True,
        "cancelled": True,
        "already_gone": False,
    }

    # QR 数据可能的 REST 序列化形状
    assert agent_mod._find_qr_value({"selector": {"qr_code": {"data": "A"}}}) == "A"
    assert agent_mod._find_qr_value({"type": "qr_code", "name": "qr_code", "config": {"data": "B"}}) == "B"
    assert agent_mod._find_qr_value({"type": "qr_code", "name": "qr_code", "data": "C"}) == "C"
    assert agent_mod._find_qr_value({"type": "string", "name": "api_key"}) is None


def test_tuya_error_map_covers_mqtt_connection_failure():
    text = agent_mod._tuya_error_text({"base": ["cannot_connect_mqtt"]})
    assert "MQTT" in text and "网络" in text
    assert "cannot_connect_mqtt" not in text


def test_tuya_sync_restart_pending_survives_new_agent_and_ack_clears(tmp_path):
    agent, ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor

    synced = agent.sync_bridge(True)
    assert synced["changed"] is True and synced["restart_required"] is True
    pending = agent.status()["bridge"]["restart_pending"]
    assert pending["action"] == "sync" and pending["version"] == "1.1.2"

    # 模拟浏览器刷新/新助手进程：待重启提示来自 data_dir 文件，不在 JS 内存里。
    agent2 = agent_mod.TuyaCloudAgent(config, ha=ha, vendor_dir=vendor)
    assert agent2.status()["bridge"]["restart_pending"]["action"] == "sync"

    assert agent2.ack_restart() == {"ok": True, "cleared": True}
    assert agent2.status()["bridge"]["restart_pending"] is None
    assert agent2.ack_restart() == {"ok": True, "cleared": True}


def test_status_and_start_tuya_report_not_loaded_until_restart(tmp_path):
    agent, ha, config = build_env(tmp_path)
    _drop_tuya_entries(config)
    ha.flow_handlers = []
    bridge = agent.status()["bridge"]
    assert bridge["installed"] is True
    assert bridge["entries"] == []
    assert bridge["config_flow_ready"] is False
    assert "重启 Home Assistant" in bridge["config_flow_error"]
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.start_tuya_integration()
    assert excinfo.value.code == "bridge_not_loaded"
    assert "重启 Home Assistant" in excinfo.value.message


def test_http_health_and_post_requires_ui_header_and_confirm(tmp_path):
    agent, _ha, _config = build_env(tmp_path)
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:
            assert json.loads(resp.read())["ok"] is True
        with urllib.request.urlopen(base + "/status", timeout=5) as resp:
            assert json.loads(resp.read())["bridge"]["installed"] is True

        body = json.dumps({"confirm": True}).encode("utf-8")
        req = urllib.request.Request(
            base + "/install", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=5)
        assert excinfo.value.code == 403

        req.add_header("X-Huijian-UI", "1")
        # 已安装（目标目录存在）→ 助手拒绝覆盖，而不是 200
        with pytest.raises(urllib.error.HTTPError) as excinfo2:
            urllib.request.urlopen(req, timeout=5)
        assert excinfo2.value.code == 409
        payload = json.loads(excinfo2.value.read().decode("utf-8"))
        assert payload["code"] == "already_installed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_confirm_tuya_bind_recovers_existing_entry_after_flow_gone(tmp_path):
    agent, ha, _config = build_env(tmp_path)
    result = agent.confirm_tuya_bind("flow-gone")
    assert result["ok"] is True and result["created"] is True
    assert result["resumed"] is True
    assert result["entry_id"] == ENTRY_ID
    assert ("GET", "/config/config_entries/flow/flow-gone", None) in ha.calls
    assert not [c for c in ha.calls if c[0] == "DELETE"]


def test_confirm_tuya_bind_recovers_after_timeout_entry_written(tmp_path, monkeypatch):
    agent, ha, _config = build_env(tmp_path)
    monkeypatch.setattr(agent, "_require_tuya_integration_ready", lambda: None)
    rows: list[dict] = []
    monkeypatch.setattr(agent, "_bridge_entries", lambda: list(rows))

    def fake_request(method, path, payload=None, *, timeout=None):
        if method == "POST" and path == "/config/config_entries/flow/flow-timeout":
            rows.append({"entry_id": "entry-timeout", "title": "Tuya Gateway"})
            raise agent_mod.AgentError("请求超时", 502, "integration_flow_failed")
        if method == "GET" and path == "/config/config_entries/flow/flow-timeout":
            raise agent_mod.AgentError(
                "HA API GET 失败（HTTP 404）：Invalid flow specified",
                502,
                "ha_api_error",
            )
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(ha, "request", fake_request)
    result = agent.confirm_tuya_bind("flow-timeout")
    assert result["ok"] is True and result["created"] is True
    assert result["resumed"] is True
    assert result["entry_id"] == "entry-timeout"


def test_sync_tuya_bridge_preserves_runtime_rules_cache(tmp_path):
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
    )
    (vendor / "patched.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    (target / "rules").mkdir(parents=True, exist_ok=True)
    (target / "rules" / "rules.json").write_text('{"rule_version":7}', encoding="utf-8")
    result = agent.sync_bridge(True)
    assert result["changed"] is True
    assert result["rules_cache_preserved"] is True
    assert (target / "rules" / "rules.json").read_text(encoding="utf-8") == '{"rule_version":7}'
    assert (target / "patched.py").read_text(encoding="utf-8") == "# patched\n"


def test_tuya_newer_installed_does_not_advertise_or_allow_downgrade(tmp_path):
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("old bundled\n", encoding="utf-8")
    agent.vendor_dir = vendor
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    (target / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.2.0"}), encoding="utf-8"
    )
    bridge = agent.status()["bridge"]
    assert bridge["update_available"] is False
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "installed_newer"


def test_install_tuya_bridge_repairs_invalid_directory(tmp_path):
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("fresh code\n", encoding="utf-8")
    agent.vendor_dir = vendor
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    (target / "manifest.json").unlink()
    assert agent.status()["bridge"]["installed"] is False
    result = agent.install_bridge(True)
    assert result["ok"] is True and result["repaired_invalid"] is True
    assert result["backup"]
    assert (target / "manifest.json").is_file()
    assert (target / "hello.py").read_text(encoding="utf-8") == "fresh code\n"


def test_sync_refuses_unreadable_vendor_digest_instead_of_claiming_no_change(
    tmp_path, monkeypatch
):
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    real_digest = agent._dir_digest

    def fake_digest(directory):
        if Path(directory) == vendor:
            return None
        return real_digest(directory)

    monkeypatch.setattr(agent, "_dir_digest", fake_digest)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "vendor_missing"
    # 不能假报“已是内置版本”，也不能拿空指纹覆盖现有安装。
    assert not (target / "hello.py").exists()
    assert (target / "manifest.json").is_file()


def test_sync_verifies_written_tree_and_rolls_back_on_mismatch(tmp_path, monkeypatch):
    agent, _ha, config = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "tuya_cloud_ha_bridge", "version": "1.1.2"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor
    target = config / "custom_components" / "tuya_cloud_ha_bridge"
    real_digest = agent._dir_digest

    def fake_digest(directory):
        if Path(directory) == target and (target / "hello.py").exists():
            return "0" * 64
        return real_digest(directory)

    monkeypatch.setattr(agent, "_dir_digest", fake_digest)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "sync_verify_failed"
    assert excinfo.value.status == 500
    # 替换完但写后自验不通过时必须恢复旧目录，而不是留下半截/错误版本。
    assert not (target / "hello.py").exists()
    assert (target / "manifest.json").is_file()
