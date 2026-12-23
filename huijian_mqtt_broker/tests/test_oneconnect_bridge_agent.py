# -*- coding: utf-8 -*-
"""华为智慧生活页签助手（oneconnect_bridge_agent.py）的行为测试。

全部在临时目录 + 假 HA 客户端上跑，不碰真实 HA 配置，也不调真实华为云。
"""
from __future__ import annotations

import json
import shutil
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

import oneconnect_bridge_agent as agent_mod


SERIAL = "A5D81406995F4C5F"
ENTRY_ID = "entry-one"
RELOAD_ENTITY = "button.zhi_kong_wang_guan"
COVER_ID = "cover.kai_chuang_qi_123f_0003_36_kai_chuang_qi"
COVER_UID = "10012250123f_5007343c0003_cover"


class FakeHA:
    def __init__(self) -> None:
        self.version = "2026.12.3"
        self.states: dict[str, dict] = {}
        self.overview: dict = {"devices": []}
        self.calls: list[tuple[str, str, object]] = []
        self.on_press = None

    def request(self, method: str, path: str, payload=None, *, timeout=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": self.version}
        if method == "GET" and path == "/states":
            return list(self.states.values())
        if method == "GET" and path == "/window_controller_gateway/ha_overview":
            return self.overview
        if method == "POST" and path == "/services/button/press":
            if self.on_press:
                self.on_press(payload)
            return []
        raise AssertionError(f"unexpected HA request: {method} {path}")


def _state(entity_id: str, state: str, attributes: dict | None = None) -> dict:
    return {"entity_id": entity_id, "state": state, "attributes": attributes or {}}


def build_env(tmp_path: Path, *, version: str = "2026.12.3", mapping_enabled: bool = True):
    config = tmp_path / "config"
    data = tmp_path / "data"
    (config / ".storage").mkdir(parents=True)
    (config / "custom_components" / "oneconnect_bridge").mkdir(parents=True)
    (config / "custom_components" / "oneconnect_bridge" / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}), encoding="utf-8"
    )
    (config / ".HA_VERSION").write_text(version, encoding="utf-8")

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
            "entity_id": "button.zhi_kong_wang_guan",
            "platform": "oneconnect_bridge",
            "unique_id": f"{SERIAL}_reload_children",
            "original_name": "重载子设备配置",
            "name": None,
            "disabled_by": None,
        },
        {
            "entity_id": "binary_sensor.zhi_kong_wang_guan_connectivity",
            "platform": "oneconnect_bridge",
            "unique_id": f"{SERIAL}_online",
            "original_name": "在线",
            "name": None,
            "disabled_by": None,
        },
        {
            "entity_id": "sensor.zhi_kong_wang_guan_2",
            "platform": "oneconnect_bridge",
            "unique_id": f"{SERIAL}_child_count",
            "original_name": "子设备数量",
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
                            "domain": "oneconnect_bridge",
                            "title": SERIAL,
                            "data": {"serial": SERIAL, "interface_ip": "192.168.1.91"},
                            "disabled_by": None,
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    gateway_dir = config / ".storage" / "oneconnect_bridge" / "gateways" / SERIAL
    gateway_dir.mkdir(parents=True)
    mapping_text = (
        "# manual comment must survive\n"
        "schema: 1\n"
        "enabled: " + ("true" if mapping_enabled else "false") + "\n"
        'gateway_serial: ""\n'
        "\n"
        "children:\n"
        "  color_bulb_9mu7:\n"
        "    product:\n"
        "      prod_id: 9MU7\n"
        '      device_type: "119"\n'
        "      friendly_name: 智控灯泡\n"
        "    bindings:\n"
        "      - sid: switch\n"
        "        entities: [light.REPLACE_WITH_COLOR_BULB]\n"
    )
    (gateway_dir / "mapping.yaml").write_text(mapping_text, encoding="utf-8")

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
        RELOAD_ENTITY: _state(RELOAD_ENTITY, "unknown"),
        "binary_sensor.zhi_kong_wang_guan_connectivity": _state(
            "binary_sensor.zhi_kong_wang_guan_connectivity", "on"
        ),
        "sensor.zhi_kong_wang_guan_2": _state("sensor.zhi_kong_wang_guan_2", "1"),
    }
    agent = agent_mod.OneConnectAgent(
        config, data, ha=ha, vendor_dir=None, registration_wait=0.1
    )
    return agent, ha, config, gateway_dir


def enable(agent) -> None:
    agent.set_enabled(True)


def add_related_entities(tmp_path: Path, ha: FakeHA, base: str = "10012250123f_5007343c0003"):
    """Add 5005-style related entities (tilt button, speed/strength, battery/status)."""

    registry_path = tmp_path / "config" / ".storage" / "core.entity_registry"
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    entities = data["data"]["entities"]

    def add(entity_id: str, unique_id: str, original_name: str):
        entities.append(
            {
                "entity_id": entity_id,
                "platform": "window_controller_gateway",
                "unique_id": unique_id,
                "original_name": original_name,
                "name": None,
                "disabled_by": None,
            }
        )

    add("button.test_tilt", f"{base}_a", "内倒")
    add("number.test_speed", f"{base}_speed", "速度")
    add("number.test_strength", f"{base}_strength", "力度")
    add("sensor.test_battery", f"{base}_battery", "电池电压")
    add("sensor.test_status", f"{base}_status", "状态")
    registry_path.write_text(json.dumps(data), encoding="utf-8")
    ha.states.update(
        {
            "button.test_tilt": _state("button.test_tilt", "unknown"),
            "number.test_speed": _state("number.test_speed", "57.0"),
            "number.test_strength": _state("number.test_strength", "58.0"),
            "sensor.test_battery": _state("sensor.test_battery", "11.8"),
            "sensor.test_status": _state("sensor.test_status", "closed"),
        }
    )


def test_openers_expose_tilt_and_related_entity_ids(tmp_path):
    agent, ha, _config, _gw = build_env(tmp_path)
    add_related_entities(tmp_path, ha)
    item = agent.openers()["items"][0]
    assert item["tilt_capable"] is True
    assert item["tilt_entity_id"] == "button.test_tilt"
    assert item["speed_entity_id"] == "number.test_speed"
    assert item["strength_entity_id"] == "number.test_strength"
    assert item["battery_entity_id"] == "sensor.test_battery"
    assert item["status_entity_id"] == "sensor.test_status"


def test_2r8r_full_features_load_battery_speed_torque_and_status(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    add_related_entities(tmp_path, ha)
    key = agent_mod.managed_child_key("5007343c0003")
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")

    result = agent.save_mapping(ENTRY_ID, [COVER_ID], "2R8R")
    assert result["ok"] is True
    product = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))[
        "children"
    ][key]["product"]
    services = {service["sid"]: service for service in product["services"]}
    assert set(services) == {"action", "opener", "battery", "switchSpeed", "torque", "openStatus"}
    assert services["battery"]["st"] == "battery"
    assert services["battery"]["contract"] == {"voltage_min": 9.5, "voltage_max": 12.6}
    assert services["switchSpeed"]["contract"] == {"max_gear": 9}
    assert services["torque"]["contract"] == {"max_gear": 9}
    assert services["openStatus"]["st"] == "status"
    assert services["openStatus"]["contract"]["states"] == {"closed": 0, "open": 1}
    bindings = {
        binding["sid"]: binding["entities"][0]
        for binding in yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))[
            "children"
        ][key]["bindings"]
    }
    assert bindings["battery"] == "sensor.test_battery"
    assert bindings["switchSpeed"] == "number.test_speed"
    assert bindings["torque"] == "number.test_strength"
    assert bindings["openStatus"] == "sensor.test_status"


def test_2qkp_tilt_requires_tilt_button_and_maps_102_to_tilt(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID], "2QKP")
    assert excinfo.value.code == "tilt_required"

    add_related_entities(tmp_path, ha)
    key = agent_mod.managed_child_key("5007343c0003")
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    result = agent.save_mapping(ENTRY_ID, [COVER_ID], "2QKP")
    assert result["ok"] is True
    child = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))[
        "children"
    ][key]
    product = child["product"]
    assert product["prod_id"] == "2QKP"
    assert product["manufacturer"] == "fzy"
    assert product["model"] == "CB3CPKVH"
    assert product["protocol_type"] == 1
    action = product["services"][0]
    assert action["sid"] == "action"
    assert action["contract"]["commands"][102] == "tilt"
    assert action["contract"]["commands"][0] == "close"
    assert action["contract"]["tilt_entity"] == "button.test_tilt"
    assert "battery" not in {service["sid"] for service in product["services"]}


def test_build_ha_child_plan_for_light_climate_switch():
    template, light = agent_mod.build_ha_child_plan(
        {
            "domain": "light", "entity_id": "light.test_lamp", "name": "射灯",
            "room": "办公室", "supports_brightness": True, "supports_color_temp": True,
        }
    )
    assert template == "9MU7"
    assert light["product"]["prod_id"] == "9MU7"
    assert [s["sid"] for s in light["product"]["services"]] == ["switch", "brightness", "cct"]
    assert light["product"]["services"][1]["contract"] == {"min": 1, "max": 100, "step": 1}

    template, climate = agent_mod.build_ha_child_plan(
        {
            "domain": "climate", "entity_id": "climate.test_ac", "name": "客厅空调",
            "room": "客厅",
            "hvac_modes": ["off", "cool", "heat", "fan_only", "auto", "dry"],
            "fan_modes": ["auto", "level1", "level2", "level3", "level4", "level5", "level6", "level7"],
        }
    )
    assert template == "9MXO"
    services = {s["sid"]: s for s in climate["product"]["services"]}
    assert set(services) == {"switch", "mode", "temperature", "fan"}
    assert services["switch"]["contract"] == {"on_mode": "cool"}
    assert services["mode"]["contract"]["values"] == {"cool": 2, "heat": 3, "fan_only": 4}
    assert services["fan"]["contract"]["gear_values"] == {
        "auto": 0, "level1": 1, "level4": 2, "level7": 3,
    }
    assert services["fan"]["contract"]["direction_enabled"] is False

    template, switch = agent_mod.build_ha_child_plan(
        {"domain": "switch", "entity_id": "switch.test", "name": "测试开关", "room": "客厅"}
    )
    assert template == "9MTX"
    assert switch["product"]["services"][0]["contract"] == {"on_type": "bool"}


def test_ha_devices_and_save_ha_mapping(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    ha.overview = {
        "devices": [
            {
                "domain": "light", "entity_id": "light.test_lamp", "name": "射灯",
                "room": "办公室", "type_label": "灯光", "supports_brightness": True,
                "supports_color_temp": False, "online": True,
            },
            {
                "domain": "climate", "entity_id": "climate.test_ac", "name": "会议室空调",
                "room": "会议室", "type_label": "空调", "online": True,
                "hvac_modes": ["off", "cool", "heat", "fan_only", "auto", "dry"],
                "fan_modes": ["auto", "level1", "level2", "level3", "level4", "level5", "level6", "level7"],
            },
            {"domain": "media_player", "entity_id": "media_player.test", "name": "音箱", "room": "客厅"},
        ]
    }
    listing = agent.ha_devices()
    assert listing["supported_count"] == 2
    assert listing["unsupported_count"] == 1
    assert {item["template"] for item in listing["items"]} == {"9MU7", "9MXO"}

    key = "huijian_ha_light_test_lamp"
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    result = agent.save_ha_mapping(ENTRY_ID, ["light.test_lamp"])
    assert result["ok"] is True
    assert result["kind"] == "ha"
    assert result["added"][0]["key"] == key
    assert result["added"][0]["template"] == "9MU7"
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    product = mapping["children"][key]["product"]
    assert product["prod_id"] == "9MU7"
    assert product["device_type"] == "119"
    assert product["friendly_name"] == "办公室 射灯"
    assert [s["sid"] for s in product["services"]] == ["switch", "brightness"]


def test_remove_mapping_deletes_managed_child_keeps_manual_and_reloads(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    assert agent.save_mapping(ENTRY_ID, [COVER_ID], "2R8R")["ok"] is True

    # The Bridge's reload handler removes the child directory after cloud deletion.
    ha.on_press = lambda _payload: shutil.rmtree(gateway_dir / "children" / key, ignore_errors=True)
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is True
    assert result["removed"] == key
    assert result["comments_preserved"] is True
    text = (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")
    assert key not in text
    assert "color_bulb_9mu7" in text
    assert "# manual comment must survive" in text
    assert (gateway_dir / result["backup"]).is_file()
    assert any(
        method == "POST" and path == "/services/button/press"
        for method, path, _payload in ha.calls
    )


def test_remove_mapping_supports_manual_child_and_rejects_unknown(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = "color_bulb_9mu7"
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    ha.on_press = lambda _payload: shutil.rmtree(gateway_dir / "children" / key, ignore_errors=True)
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is True
    assert result["removed"] == key
    assert result["comments_preserved"] is True
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert key not in mapping["children"]
    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.remove_mapping(ENTRY_ID, "huijian_missing")
    assert excinfo2.value.code == "not_found"


def test_child_material_exists_treats_oserror_as_missing(tmp_path, monkeypatch):
    def boom(self):
        raise OSError(59, "unexpected network error")

    monkeypatch.setattr(Path, "is_file", boom)
    assert agent_mod._child_material_exists(tmp_path, "huijian_opener_x") is False


def test_remove_mapping_smb_probe_error_after_successful_reload_does_not_false_fail(
    tmp_path, monkeypatch
):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    assert agent.save_mapping(ENTRY_ID, [COVER_ID], "2R8R")["ok"] is True

    original_is_file = Path.is_file

    def flaky(self):
        if self.name == "material.json":
            raise OSError(59, "unexpected network error")
        return original_is_file(self)

    ha.on_press = lambda _payload: shutil.rmtree(gateway_dir / "children" / key, ignore_errors=True)
    monkeypatch.setattr(Path, "is_file", flaky)
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is True
    assert "warning" in result["reload"]
    assert "SMB" in result["reload"]["warning"]
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert key not in mapping["children"]


def test_remove_ha_mapping_after_save(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    ha.overview = {
        "devices": [
            {
                "domain": "light", "entity_id": "light.test_lamp", "name": "射灯",
                "room": "办公室", "type_label": "灯光", "supports_brightness": True,
                "supports_color_temp": False, "online": True,
            }
        ]
    }
    key = "huijian_ha_light_test_lamp"
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")
    assert agent.save_ha_mapping(ENTRY_ID, ["light.test_lamp"])["ok"] is True
    ha.on_press = lambda _payload: shutil.rmtree(gateway_dir / "children" / key, ignore_errors=True)
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is True
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert key not in mapping["children"]


def test_feature_defaults_off_and_readonly_status(tmp_path):
    agent, ha, _config, _gw = build_env(tmp_path)
    status = agent.status()
    assert status["ok"] is True
    assert status["enabled"] is False
    assert status["ha_version_ok"] is True
    assert status["bridge"]["installed"] is True
    assert len(status["bridge"]["entries"]) == 1
    gateway = status["bridge"]["entries"][0]
    assert gateway["online"] is True
    assert gateway["reload_entity_id"] == RELOAD_ENTITY
    # 只读 status 不应写任何文件
    assert not (tmp_path / "data").exists() or not (tmp_path / "data" / "oneconnect_bridge_ui.json").exists()


def test_openers_identified_by_integration_and_unique_id_not_name(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    result = agent.openers()
    ids = [item["entity_id"] for item in result["items"]]
    assert ids == [COVER_ID, "cover.shu_fang_second"]
    assert all(item["mapped"] == [] for item in result["items"])
    assert result["items"][0]["name"] == "后装平开1 开窗器"
    assert result["items"][0]["device_sn"] == "5007343c0003"


def test_status_exposes_selectable_product_models(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    models = {item["id"]: item for item in agent.status()["models"]}
    assert set(models) == {"9MY5", "2R8R", "2QKP", "2OY9"}
    assert models["2R8R"]["label"] == "慧尖内开窗"
    assert models["2R8R"]["exposure"] == "开窗器"
    assert models["9MY5"]["exposure"] == "窗帘"
    assert models["2QKP"]["label"] == "慧尖内倒窗"
    assert models["2OY9"]["label"] == "杜亚外开窗"
    assert models["2OY9"]["exposure"] == "开窗器"
    assert models["2R8R"]["verified"] is False


def test_2oy9_duya_open_window_fields_battery_speed_torque_no_status(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    add_related_entities(tmp_path, ha)
    key = agent_mod.managed_child_key("5007343c0003")
    (gateway_dir / "children" / key).mkdir(parents=True)
    (gateway_dir / "children" / key / "material.json").write_text("{}", encoding="utf-8")

    result = agent.save_mapping(ENTRY_ID, [COVER_ID], "2OY9")
    assert result["ok"] is True
    child = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))[
        "children"
    ][key]
    product = child["product"]
    assert product["prod_id"] == "2OY9"
    assert product["sub_prod_id"] == "00"
    assert product["device_type"] == "02C"
    assert product["manufacturer"] == "012"
    assert product["model"] == "KC1"
    assert product["protocol_type"] == 6
    assert product["known_fields_only"] is False
    services = {service["sid"]: service for service in product["services"]}
    assert set(services) == {"action", "opener", "battery", "switchSpeed", "torque"}
    assert "openStatus" not in services
    assert services["action"]["contract"]["commands"] == {
        0: "close", 1: "open", 2: "stop",
    }
    assert services["opener"]["contract"] == {"invert": False}
    assert services["battery"]["contract"] == {"voltage_min": 9.5, "voltage_max": 12.6}
    assert services["switchSpeed"]["contract"] == {"max_gear": 9}
    assert services["torque"]["contract"] == {"max_gear": 9}
    bindings = {
        binding["sid"]: binding["entities"][0] for binding in child["bindings"]
    }
    assert bindings["battery"] == "sensor.test_battery"
    assert bindings["switchSpeed"] == "number.test_speed"
    assert bindings["torque"] == "number.test_strength"
    assert "openStatus" not in bindings


def test_version_gate_blocks_enable_and_status_shows_gate(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path, version="2026.9.4")
    status = agent.status()
    assert status["ha_version_ok"] is False
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.set_enabled(True)
    assert "低于" in str(excinfo.value) or "版本" in str(excinfo.value)


def test_save_requires_enabled(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert excinfo.value.code == "disabled"


def test_save_appends_9my5_child_keeps_comments_and_reloads(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    child_dir = gateway_dir / "children" / key
    child_dir.mkdir(parents=True)
    (child_dir / "material.json").write_text("{}", encoding="utf-8")

    result = agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert result["ok"] is True
    assert result["saved"] is True
    assert result["comments_preserved"] is True
    assert [item["key"] for item in result["added"]] == [key]
    assert (gateway_dir / result["backup"]).is_file()
    assert any(
        method == "POST" and path == "/services/button/press"
        and payload == {"entity_id": RELOAD_ENTITY}
        for method, path, payload in ha.calls
    )
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert "color_bulb_9mu7" in mapping["children"]  # 手工条目原样保留
    child = mapping["children"][key]
    assert child["product"]["prod_id"] == "9MY5"
    assert child["product"]["device_type"] == "01C"
    assert child["product"]["friendly_name"] == "后装平开1 开窗器"
    action = child["product"]["services"][0]
    # 开窗器实际枚举是 0=关 1=开 2=停，必须显式覆盖 Bridge 默认（0=开 1=关）
    assert action["contract"]["commands"] == {0: "close", 1: "open", 2: "stop"}
    assert child["bindings"][0]["entities"] == [COVER_ID]
    assert child["bindings"][1]["sid"] == "opener"
    assert "# manual comment must survive" in (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")


def test_save_rejects_already_mapped_entity(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["saved"] is True  # wait -> pending 也先写入了
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert excinfo.value.code == "already_mapped"


def test_save_2r8r_writes_custom_product_fields_and_invert_false(tmp_path):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    child_dir = gateway_dir / "children" / key
    child_dir.mkdir(parents=True)
    (child_dir / "material.json").write_text("{}", encoding="utf-8")

    result = agent.save_mapping(ENTRY_ID, [COVER_ID], "2R8R")
    assert result["ok"] is True
    assert result["model"] == "2R8R"
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    product = mapping["children"][key]["product"]
    assert product["prod_id"] == "2R8R"
    assert product["sub_prod_id"] == "00"
    assert product["device_type"] == "02C"
    assert product["manufacturer"] == "fzy"
    assert product["model"] == "BWN4PYH"
    # Profile protocolType = "Mesh" -> IotcProtType.IOTC_PROT_TYPE_BLE_MESH = 6
    assert product["protocol_type"] == 6
    assert product["setup_type"] == 0
    assert product["known_fields_only"] is False
    action = product["services"][0]
    opener = product["services"][1]
    assert action["sid"] == "action"
    assert action["contract"]["commands"] == {0: "close", 1: "open", 2: "stop"}
    # 2R8R Profile: target descCh "100是全开" → 与 HA 同向，必须不是 invert:true
    assert opener["sid"] == "opener"
    assert opener["contract"] == {"invert": False}
    bindings = mapping["children"][key]["bindings"]
    assert [b["sid"] for b in bindings] == ["action", "opener"]
    assert any(
        method == "POST" and path == "/services/button/press"
        and payload == {"entity_id": RELOAD_ENTITY}
        for method, path, payload in ha.calls
    )


def test_save_rejects_unknown_product_model(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID], "2ACW")
    assert excinfo.value.code == "unknown_model"


def test_save_rejects_mapping_disabled(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path, mapping_enabled=False)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert excinfo.value.code == "mapping_disabled"


def test_save_rejects_entity_not_from_our_integration(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, ["cover.fake_open_er"])
    assert excinfo.value.code == "unknown_entity"


def test_install_bridge_from_vendor_requires_confirmation_and_never_overwrites(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    # 先让目标目录不存在（前面 fixture 建的空目录）
    target = tmp_path / "config" / "custom_components" / "oneconnect_bridge"
    (target / "manifest.json").unlink()
    target.rmdir()
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("# vendor\n", encoding="utf-8")
    agent.vendor_dir = vendor

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(False)
    assert excinfo.value.code == "confirm_required"
    result = agent.install_bridge(True)
    assert result["ok"] is True
    assert (target / "hello.py").is_file()
    assert (target / "manifest.json").is_file()
    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.install_bridge(True)
    assert excinfo2.value.code == "already_installed"


def test_http_get_health_and_post_requires_ui_header(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    server = agent_mod.make_server(agent, "127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(base + "/health", timeout=5) as resp:
            assert json.loads(resp.read())["ok"] is True
        req = urllib.request.Request(
            base + "/enabled",
            data=json.dumps({"enabled": True}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(req, timeout=5)
        assert excinfo.value.code == 403
        req.add_header("X-Huijian-UI", "1")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.loads(resp.read())["enabled"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
