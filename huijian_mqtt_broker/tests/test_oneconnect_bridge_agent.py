# -*- coding: utf-8 -*-
"""华为智慧生活页签助手（oneconnect_bridge_agent.py）的行为测试。

全部在临时目录 + 假 HA 客户端上跑，不碰真实 HA 配置，也不调真实华为云。
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

import oneconnect_bridge_agent as agent_mod
from oneconnect_bridge_test_support import (
    prune_removed_children_via_real_bridge,
    write_valid_child_material,
)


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
        self.flow_handlers = ["oneconnect_bridge", "homekit", "tuya_cloud_ha_bridge"]

    def request(self, method: str, path: str, payload=None, *, timeout=None):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": self.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return list(self.flow_handlers)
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


def test_removed_oem_models_are_rejected(tmp_path):
    """2026-12-24：2R8R / 2QKP 与残缺档 2ACW 均不可选。

    2R8R/2QKP 的 H5 mask 依赖未满足；2ACW 缺 accessType/uriInfo 云目录
    字段，注册成功但 App 不展示。2OY9 通过 virtual switch/mode/travel
    解锁 H5，另行测试。
    """
    agent, _ha, _config, _gateway_dir = build_env(tmp_path)
    enable(agent)
    for model in ("2R8R", "2QKP", "2ACW"):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            agent.save_mapping(ENTRY_ID, [COVER_ID], model)
        assert excinfo.value.code == "unknown_model"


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
    write_valid_child_material(gateway_dir, key, product_id="9MU7")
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
    write_valid_child_material(gateway_dir, key)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["ok"] is True

    # 真实 ChildManager 在假云端返回 errcode=0 后才会清理本地。
    ha.on_press = lambda _payload: prune_removed_children_via_real_bridge(gateway_dir)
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
    write_valid_child_material(gateway_dir, key, product_id="9MU7")
    ha.on_press = lambda _payload: prune_removed_children_via_real_bridge(gateway_dir)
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


def test_remove_mapping_smb_probe_error_after_button_success_does_not_claim_deleted(
    tmp_path, monkeypatch
):
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, key)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["ok"] is True

    original_is_file = Path.is_file

    def flaky(self):
        if self.name == "material.json":
            raise OSError(59, "unexpected network error")
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", flaky)
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is False
    assert "warning" in result["reload"]
    assert "SMB" in result["reload"]["warning"]
    assert "重载子设备配置" in result["error"]
    # 当前 Path.is_file 仍被本用例故意注入 OSError，用原始实现核实文件没被删。
    assert original_is_file(gateway_dir / "children" / key / "material.json")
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
    write_valid_child_material(gateway_dir, key, product_id="9MU7")
    assert agent.save_ha_mapping(ENTRY_ID, ["light.test_lamp"])["ok"] is True
    ha.on_press = lambda _payload: prune_removed_children_via_real_bridge(gateway_dir)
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
    assert set(models) == {"9MY5", "2OY9"}
    assert models["9MY5"]["label"] == "智控窗帘"
    assert models["9MY5"]["exposure"] == "窗帘"
    assert models["9MY5"]["verified"] is True
    assert models["2OY9"]["label"] == "杜亚外开窗"
    assert models["2OY9"]["exposure"] == "开窗器"
    assert models["2OY9"]["verified"] is False


def test_2oy9_duya_mapping_adds_virtual_gate_services(tmp_path):
    """2OY9 杜亚外开窗：action/opener + 虚拟开关/模式/行程 + 10档速度/力度 + 电量。

    H5 isActive 需要 switch.on / mode.mode / travel.length 非 0；慧尖没有
    等价的 HA 实体，所以这三项用 contract.virtual 提供；速度/力度绑定真实
    number 实体（10档=10..100%），电量绑定电压传感器（9.5..12.6V 估算）。
    """
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    add_related_entities(tmp_path, ha)
    key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, key, product_id="2OY9", sub_product_id="00")

    result = agent.save_mapping(ENTRY_ID, [COVER_ID], "2OY9")
    assert result["ok"] is True
    assert result["model"] == "2OY9"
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
    assert product["setup_type"] == 0
    assert product["known_fields_only"] is False
    services = {service["sid"]: service for service in product["services"]}
    assert set(services) == {
        "action", "opener", "switch", "mode", "travel",
        "switchSpeed", "torque", "battery",
    }
    assert services["action"]["st"] == "action"
    assert services["action"]["contract"] == {
        "commands": {0: "close", 1: "open", 2: "stop"},
    }
    assert services["opener"]["st"] == "opener"
    assert services["opener"]["contract"] == {"invert": False}
    assert services["switch"]["contract"] == {"virtual": {"on": 1}}
    assert services["mode"]["contract"] == {"virtual": {"mode": 1}}
    assert services["travel"]["contract"] == {
        "virtual": {"length": 500, "setLength": 500},
    }
    # App 中速度/力度各 10 档：10% 为 1 档，100% 为 10 档（enum 0..9）
    assert services["switchSpeed"]["st"] == "action"
    assert services["switchSpeed"]["contract"] == {"levels": 10, "min_percent": 10}
    assert services["torque"]["st"] == "action"
    assert services["torque"]["contract"] == {"levels": 10, "min_percent": 10}
    # 电量按电压估算（当前只要 level；level 下限 1，符合 2OY9 Profile）
    assert services["battery"]["st"] == "battery"
    assert services["battery"]["contract"] == {
        "voltage_min": 9.5, "voltage_max": 12.6, "level_min": 1,
    }
    # 2OY9 没有 openStatus；不要再夹带
    assert "openStatus" not in services
    bindings = {binding["sid"]: binding["entities"] for binding in child["bindings"]}
    assert bindings == {
        "action": [COVER_ID],
        "opener": [COVER_ID],
        "switch": [COVER_ID],
        "mode": [COVER_ID],
        "travel": [COVER_ID],
        "switchSpeed": ["number.test_speed"],
        "torque": ["number.test_strength"],
        "battery": ["sensor.test_battery"],
    }


def test_2oy9_travel_length_is_configurable_and_bounded():
    child = agent_mod.build_child_plan(COVER_ID, "下1 开窗器", "2OY9", travel_length=320)
    travel = next(s for s in child["product"]["services"] if s["sid"] == "travel")
    assert travel["contract"] == {"virtual": {"length": 320, "setLength": 320}}
    # 不能是 0 / 负数 / 超范围 / 非数字：0 会让 H5 mask 一直不解除
    for bad in (0, -1, 5001, "abc", True):
        with pytest.raises(ValueError):
            agent_mod.build_child_plan(COVER_ID, "下1 开窗器", "2OY9", travel_length=bad)
    # 9MY5 无 travel 服务，忽略该参数
    child9 = agent_mod.build_child_plan(COVER_ID, "测试 开窗器", "9MY5", travel_length=0)
    assert {s["sid"] for s in child9["product"]["services"]} == {"leftAction", "opener"}


def test_default_model_mapping_has_only_action_and_opener(tmp_path):
    """下架 OEM 后，唯一物模型 9MY5 的生成结果只剩 leftAction + opener。

    以前 2R8R/2OY9 映射会附带 battery/switchSpeed/torque/openStatus；这些
    OEM 参数实测值不对，已被本次一并删除，防止任何残留服务再被写回。
    """
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    add_related_entities(tmp_path, ha)
    key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, key)

    result = agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert result["ok"] is True
    child = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))[
        "children"
    ][key]
    product = child["product"]
    assert product["prod_id"] == "9MY5"
    services = {service["sid"]: service for service in product["services"]}
    assert set(services) == {"leftAction", "opener"}
    assert services["leftAction"]["contract"] == {
        "commands": {0: "close", 1: "open", 2: "stop"},
    }
    assert "contract" not in services["opener"]  # 9MY5 用 Bridge 默认（invert=false）
    bindings = {
        binding["sid"]: binding["entities"][0] for binding in child["bindings"]
    }
    assert set(bindings) == {"leftAction", "opener"}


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
    write_valid_child_material(gateway_dir, key)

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


def test_save_rejects_unknown_product_model(tmp_path):
    agent, _ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [COVER_ID], "2ZZZ")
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
    agent.set_enabled(True)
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


def test_bridge_status_detects_patch_drift_same_version_and_syncs_with_backup(tmp_path):
    """同 manifest 版本号也可能补丁不同：必须按内容指纹提示/同步内置 Bridge。"""
    agent, _ha, _config, gateway_dir = build_env(tmp_path)
    agent.set_enabled(True)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}), encoding="utf-8"
    )
    (vendor / "hello.py").write_text("# new virtual adapter\n", encoding="utf-8")
    agent.vendor_dir = vendor

    before = agent.status()
    bridge = before["bridge"]
    assert bridge["installed"] is True
    assert bridge["version"] == bridge["vendor_version"] == "2026.11.27"
    assert bridge["vendor_matches_installed"] is False
    assert bridge["update_available"] is True

    target = tmp_path / "config" / "custom_components" / "oneconnect_bridge"
    mapping_before = (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(False)
    assert excinfo.value.code == "confirm_required"
    result = agent.sync_bridge(True)
    assert result["ok"] is True
    assert result["changed"] is True
    assert result["restart_required"] is True
    assert (target / "hello.py").read_text(encoding="utf-8") == "# new virtual adapter\n"
    assert Path(result["backup"]).is_dir()
    assert (Path(result["backup"]) / "manifest.json").is_file()
    assert (gateway_dir / "mapping.yaml").read_text(encoding="utf-8") == mapping_before
    # 同步后再查：指纹一致，不再提示
    after = agent.status()["bridge"]
    assert after["vendor_matches_installed"] is True
    assert after["update_available"] is False
    again = agent.sync_bridge(True)
    assert again["changed"] is False
    assert again["restart_required"] is False


def test_reload_error_hint_guides_bridge_sync_on_mapping_reload_failed():
    message = agent_mod._reload_error_message(
        'HA API POST /services/button/press 失败（HTTP 500）：{"message":"mapping_reload_failed"}'
    )
    assert "同步内置 Bridge 补丁" in message
    assert "重启 Home Assistant" in message
    assert agent_mod._reload_error_message("some other error") == "some other error"


def test_climate_on_mode_never_uses_off():
    """9MXO 开机不能选到 off，否则点开机会被下发成关机。"""
    def on_mode(modes):
        _template, plan = agent_mod.build_ha_child_plan({
            "entity_id": "climate.demo", "name": "空调",
            "domain": "climate", "hvac_modes": modes,
        })
        return next(
            service for service in plan["product"]["services"]
            if service["st"] == "switch"
        )["contract"]["on_mode"]

    assert on_mode(["off", "heat"]) == "heat"
    assert on_mode(["off", "heat_cool", "auto"]) == "heat_cool"
    assert on_mode(["off", "fan_only"]) == "fan_only"
    assert on_mode(["off", "cool", "heat"]) == "cool"
    assert on_mode([]) == "cool"
    with pytest.raises(ValueError, match="开机模式"):
        on_mode(["off"])


def test_bridge_install_and_sync_respect_disabled_switch(tmp_path):
    """风险开关关闭时，即使直接 POST 也不得写 Bridge 目录。"""
    agent, _ha, _config, _gw = build_env(tmp_path)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# vendor\n", encoding="utf-8")
    agent.vendor_dir = vendor
    for call in (lambda: agent.install_bridge(True), lambda: agent.sync_bridge(True)):
        with pytest.raises(agent_mod.AgentError) as excinfo:
            call()
        assert excinfo.value.code == "disabled"


def test_oneconnect_sync_restart_pending_survives_new_agent_and_ack_clears(tmp_path):
    agent, ha, _config, _gw = build_env(tmp_path)
    agent.set_enabled(True)
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# patched\n", encoding="utf-8")
    agent.vendor_dir = vendor

    synced = agent.sync_bridge(True)
    assert synced["changed"] is True and synced["restart_required"] is True
    pending = agent.status()["bridge"]["restart_pending"]
    assert pending["action"] == "sync" and pending["version"] == "2026.11.27"

    agent2 = agent_mod.OneConnectAgent(
        agent.config_dir, agent.data_dir, ha=ha, vendor_dir=vendor, registration_wait=0.1
    )
    agent2.set_enabled(True)
    assert agent2.status()["bridge"]["restart_pending"]["action"] == "sync"
    assert agent2.ack_restart() == {"ok": True, "cleared": True}
    assert agent2.status()["bridge"]["restart_pending"] is None


def test_integration_flow_creates_entry_with_lan_interface(tmp_path):
    """Web 一键添加集成：走 HA config flow，自动推荐 enp2s0 而不是 docker/hassio。"""
    agent, ha, config, _gw = build_env(tmp_path)
    enable(agent)
    entries_path = config / ".storage" / "core.config_entries"
    data = json.loads(entries_path.read_text(encoding="utf-8"))
    data["data"]["entries"] = [
        e for e in data["data"]["entries"] if e.get("domain") != "oneconnect_bridge"
    ]
    entries_path.write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": ha.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return ["oneconnect_bridge"]
        if method == "POST" and path == "/config/config_entries/flow":
            return {
                "type": "form", "flow_id": "flow-1", "handler": "oneconnect_bridge",
                "step_id": "user", "errors": {},
                "data_schema": [{
                    "type": "select", "name": "interface_ip", "required": True,
                    "options": [
                        ["172.30.232.1", "docker0 — 172.30.232.1"],
                        ["172.30.32.1", "hassio — 172.30.32.1"],
                        ["100.74.29.12", "tailscale0 — 100.74.29.12"],
                        ["192.168.1.91", "enp2s0 — 192.168.1.91"],
                    ],
                }],
            }
        if method == "POST" and path == "/config/config_entries/flow/flow-1":
            current = json.loads(entries_path.read_text(encoding="utf-8"))
            current["data"]["entries"].append({
                "entry_id": "new-entry", "domain": "oneconnect_bridge",
                "title": "NEWSERIAL", "data": {"serial": "NEWSERIAL"},
            })
            entries_path.write_text(json.dumps(current), encoding="utf-8")
            return {"type": "create_entry", "title": "NEWSERIAL", "result": {"entry_id": "new-entry"}}
        raise AssertionError(f"unexpected HA request: {method} {path}")

    agent.ha.request = fake_request
    prepared = agent.prepare_bridge_integration()
    assert prepared["flow_id"] == "flow-1"
    assert prepared["recommended"] == "192.168.1.91"
    assert [item["value"] for item in prepared["options"]] == [
        "172.30.232.1", "172.30.32.1", "100.74.29.12", "192.168.1.91",
    ]
    flow_calls = [
        c for c in calls
        if c[1] not in ("/config", "/config/config_entries/flow_handlers")
    ]
    assert flow_calls[0] == ("POST", "/config/config_entries/flow", {"handler": "oneconnect_bridge"})

    completed = agent.complete_bridge_integration("flow-1", "192.168.1.91")
    assert completed["ok"] is True and completed["created"] is True
    assert completed["entry_id"] == "new-entry"
    assert completed["title"] == "NEWSERIAL"
    flow_calls = [
        c for c in calls
        if c[1] not in ("/config", "/config/config_entries/flow_handlers")
    ]
    assert flow_calls[1] == (
        "POST", "/config/config_entries/flow/flow-1", {"interface_ip": "192.168.1.91"}
    )
    assert [item["title"] for item in completed["entries"]] == ["NEWSERIAL"]


def test_integration_flow_rejects_when_already_added_and_can_cancel(tmp_path):
    agent, ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.prepare_bridge_integration()
    assert excinfo.value.code == "already_configured"

    calls = []

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "GET" and path == "/config":
            return {"version": ha.version}
        if method == "GET" and path == "/config/config_entries/flow_handlers":
            return ["oneconnect_bridge"]
        if method == "DELETE":
            return {"message": "Flow aborted"}
        raise AssertionError(f"unexpected HA request: {method} {path}")

    agent.ha.request = fake_request
    result = agent.cancel_bridge_flow("flow-x")
    assert result == {"ok": True, "cancelled": True}
    assert calls == [("DELETE", "/config/config_entries/flow/flow-x", None)]

    # 空接口直接拒绝，不发起 config flow 请求（只允许读 HA 版本）
    calls.clear()
    with pytest.raises(agent_mod.AgentError) as excinfo2:
        agent.complete_bridge_integration("flow-x", "")
    assert excinfo2.value.code == "interface_required"
    assert calls == [("GET", "/config", None)]


def test_status_and_add_integration_report_bridge_not_loaded_until_restart(tmp_path):
    """刚安装快照但 HA 未重启：不能显示可点的“一键添加”，应提示先重启。"""
    agent, ha, config, _gw = build_env(tmp_path)
    enable(agent)
    entries_path = config / ".storage" / "core.config_entries"
    data = json.loads(entries_path.read_text(encoding="utf-8"))
    data["data"]["entries"] = [
        e for e in data["data"]["entries"] if e.get("domain") != "oneconnect_bridge"
    ]
    entries_path.write_text(json.dumps(data), encoding="utf-8")
    ha.flow_handlers = []

    bridge = agent.status()["bridge"]
    assert bridge["installed"] is True
    assert bridge["entries"] == []
    assert bridge["config_flow_ready"] is False
    assert "重启 Home Assistant" in bridge["config_flow_error"]

    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.prepare_bridge_integration()
    assert excinfo.value.code == "bridge_not_loaded"
    assert "重启 Home Assistant" in excinfo.value.message
    assert "Invalid handler" not in excinfo.value.message


def test_pairing_pin_and_interface_options_are_available_in_web(tmp_path):
    agent, ha, _config, _gw = build_env(tmp_path)
    enable(agent)
    notification = {
        "notification_id": f"oneconnect_bridge_{SERIAL}_pairing",
        "title": "OneConnect Bridge 配对",
        "message": f"网关：**`{SERIAL}`** 正在等待配对。\n\n# PIN：654321\n\n请打开华为智慧生活。",
    }
    agent._pairing_notifications = lambda: [notification]
    gateway = agent.status()["bridge"]["entries"][0]
    assert gateway["pairing"]["pin"] == "654321"
    assert gateway["interface_ip"] == "192.168.1.91"
    refreshed = agent.refresh_pairing(ENTRY_ID, False)
    assert refreshed["pairing_available"] is True
    assert refreshed["pairing"]["pin"] == "654321"

    calls = []
    original = ha.request

    def fake_request(method, path, payload=None, *, timeout=None):
        calls.append((method, path, payload))
        if method == "POST" and path == "/config/config_entries/options/flow":
            assert payload == {"handler": ENTRY_ID}
            return {
                "type": "form", "flow_id": "opt-iface", "step_id": "init",
                "data_schema": [{
                    "type": "select", "name": "interface_ip", "required": True,
                    "default": "192.168.1.91",
                    "options": [
                        ["192.168.1.91", "enp2s0 — 192.168.1.91"],
                        ["172.30.232.1", "docker0 — 172.30.232.1"],
                    ],
                }],
            }
        if method == "POST" and path == "/config/config_entries/options/flow/opt-iface":
            return {"type": "create_entry", "title": ""}
        if method == "POST" and path == f"/config/config_entries/entry/{ENTRY_ID}/reload":
            return []
        if method == "DELETE" and path == "/config/config_entries/options/flow/opt-iface":
            return {"message": "Flow aborted"}
        return original(method, path, payload, timeout=timeout)

    ha.request = fake_request  # type: ignore[method-assign]
    started = agent.start_interface_options(ENTRY_ID)
    assert started["current"] == "192.168.1.91"
    assert [item["value"] for item in started["options"]] == [
        "192.168.1.91", "172.30.232.1",
    ]
    saved = agent.save_interface_options("opt-iface", "172.30.232.1")
    assert saved["saved"] is True
    assert calls[-1] == (
        "POST", "/config/config_entries/options/flow/opt-iface",
        {"interface_ip": "172.30.232.1"},
    )
    assert agent.cancel_options_flow("opt-iface")["cancelled"] is True
    reloaded = agent.refresh_pairing(ENTRY_ID, True)
    assert reloaded["pairing"]["pin"] == "654321"
    assert any(
        method == "POST" and path == f"/config/config_entries/entry/{ENTRY_ID}/reload"
        for method, path, _payload in calls
    )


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


def test_save_mapping_after_removing_last_child_rewrites_empty_children(tmp_path):
    """删除最后一个子设备后 children: {} 不能走文本追加（会生成非法 YAML）。"""
    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    # 初始 mapping 只有一个手工子设备；删除它后 children 变成 {}。
    removed = agent.remove_mapping(ENTRY_ID, "color_bulb_9mu7")
    assert removed["ok"] is True
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert mapping["children"] == {}

    result = agent.save_mapping(ENTRY_ID, [COVER_ID])
    assert result["saved"] is True
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    key = result["added"][0]["key"]
    assert key in mapping["children"]

    # 再删掉刚添加的设备，验证 save_ha_mapping 路径同样能处理空 children。
    assert agent.remove_mapping(ENTRY_ID, key)["ok"] is True
    ha.overview = {"devices": [{
        "domain": "light", "entity_id": "light.test_lamp", "name": "射灯",
        "room": "办公室", "type_label": "灯光", "supports_brightness": True,
        "supports_color_temp": False, "online": True,
    }]}
    ha_result = agent.save_ha_mapping(ENTRY_ID, ["light.test_lamp"])
    assert ha_result["saved"] is True
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert ha_result["added"][0]["key"] in mapping["children"]


def test_status_surfaces_pairing_notification_read_error(tmp_path, monkeypatch):
    agent, _ha, _config, _gateway_dir = build_env(tmp_path)

    def broken_notifications():
        raise agent_mod.AgentError(
            "读取 HA 配对通知失败：无法连接 HA WebSocket 或认证/协议异常",
            502,
            "pairing_notifications_unavailable",
        )

    monkeypatch.setattr(agent, "_pairing_notifications", broken_notifications)
    status = agent.status()
    assert "读取 HA 配对通知失败" in status["pairing_error"]
    assert all(entry.get("pairing") is None for entry in status["bridge"]["entries"])


def test_remove_mapping_cloud_delete_failure_keeps_state_and_reload_retry_finishes(
    tmp_path,
):
    """A2：云删 500 时不能 ok；保留 material/identity，重载按钮重试后才清理。"""

    agent, ha, _config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, key)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["ok"] is True

    def press_cloud_failure(_payload):
        try:
            prune_removed_children_via_real_bridge(gateway_dir, errcodes=(500,))
        except Exception as exc:  # 真实 HA button 把 Bridge 失败包成 HTTP 500
            raise agent_mod.AgentError(
                "HA API POST /services/button/press 失败（HTTP 500）："
                '{"code":"mapping_reload_failed","message":"cloud child delete failed"}',
                502,
                "ha_api_error",
            ) from exc

    ha.on_press = press_cloud_failure
    result = agent.remove_mapping(ENTRY_ID, key)
    assert result["ok"] is False
    assert "重载子设备配置" in result["error"]
    assert (gateway_dir / "children" / key / "material.json").is_file()
    assert (gateway_dir / "children" / key / "identity.json").is_file()
    mapping = yaml.safe_load((gateway_dir / "mapping.yaml").read_text(encoding="utf-8"))
    assert key not in mapping["children"]

    # 用户在结果卡点「再试一次重载」：云端这次成功，真实 ChildManager 才清本地。
    ha.on_press = lambda _payload: prune_removed_children_via_real_bridge(gateway_dir)
    assert agent.reload_gateway(ENTRY_ID)["ok"] is True
    assert not (gateway_dir / "children" / key).exists()


def test_entity_id_rename_is_recognized_as_mapped_and_allows_remap_after_delete(
    tmp_path,
):
    """A4：改 entity_id 后仍按 managed key 识别旧映射；阻止 _2；删旧后可重映射。"""

    agent, ha, config, gateway_dir = build_env(tmp_path)
    enable(agent)
    old_key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, old_key)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["ok"] is True

    new_cover = "cover.renamed_window"
    registry_path = config / ".storage" / "core.entity_registry"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for entity in registry["data"]["entities"]:
        if entity.get("entity_id") == COVER_ID:
            entity["entity_id"] = new_cover
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    state = ha.states.pop(COVER_ID, None)
    if state is not None:
        state["entity_id"] = new_cover
        ha.states[new_cover] = state

    item = next(
        item for item in agent.openers()["items"] if item["entity_id"] == new_cover
    )
    assert [entry["key"] for entry in item["mapped"]] == [old_key]
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.save_mapping(ENTRY_ID, [new_cover])
    assert excinfo.value.code == "already_mapped"
    children = yaml.safe_load(
        (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")
    )["children"]
    assert old_key in children
    assert f"{old_key}_2" not in children

    ha.on_press = lambda _payload: prune_removed_children_via_real_bridge(gateway_dir)
    assert agent.remove_mapping(ENTRY_ID, old_key)["ok"] is True
    assert not (gateway_dir / "children" / old_key).exists()

    # 旧 key 删除后即可用新 entity_id 重新映射，key 不再带 _2 后缀。
    ha.on_press = None
    write_valid_child_material(gateway_dir, old_key)
    result = agent.save_mapping(ENTRY_ID, [new_cover])
    assert result["ok"] is True
    children = yaml.safe_load(
        (gateway_dir / "mapping.yaml").read_text(encoding="utf-8")
    )["children"]
    assert old_key in children
    assert f"{old_key}_2" not in children


@pytest.mark.parametrize(
    "manifest_text",
    [
        None,
        "{broken json",
        "{}",
        json.dumps({"domain": "other_integration", "version": "2026.11.27"}),
        json.dumps({"domain": "oneconnect_bridge"}),
        json.dumps({"domain": "oneconnect_bridge", "version": ""}),
    ],
)
def test_invalid_installed_manifest_is_repaired_with_backup(tmp_path, manifest_text):
    """A5：目录存在但 manifest 缺失/损坏/无效 → status 未安装，install 备份后修复。"""

    agent, _ha, config, _gateway_dir = build_env(tmp_path)
    enable(agent)
    target = config / "custom_components" / "oneconnect_bridge"
    target.mkdir(parents=True, exist_ok=True)
    (target / "stale_marker.txt").write_text("keep-in-backup", encoding="utf-8")
    manifest = target / "manifest.json"
    if manifest_text is None:
        if manifest.exists():
            manifest.unlink()
    else:
        manifest.write_text(manifest_text, encoding="utf-8")
    assert agent.status()["bridge"]["installed"] is False

    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# repaired\n", encoding="utf-8")
    agent.vendor_dir = vendor

    result = agent.install_bridge(True)
    assert result["ok"] is True
    assert result["repaired_invalid"] is True
    assert result["backup"] and Path(result["backup"]).is_dir()
    assert (Path(result["backup"]) / "stale_marker.txt").read_text(
        encoding="utf-8"
    ) == "keep-in-backup"
    assert (target / "hello.py").read_text(encoding="utf-8") == "# repaired\n"
    manifest_data = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_data["domain"] == "oneconnect_bridge"
    assert manifest_data["version"] == "2026.11.27"
    assert agent.status()["bridge"]["installed"] is True
    # 修复后的有效安装仍不允许 install 再覆盖。
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.install_bridge(True)
    assert excinfo.value.code == "already_installed"


def test_installed_newer_bridge_is_not_prompted_or_downgraded(tmp_path):
    """A6：已安装版本更高时 update_available=false，sync 409 installed_newer。"""

    agent, _ha, config, _gateway_dir = build_env(tmp_path)
    enable(agent)
    target = config / "custom_components" / "oneconnect_bridge"
    (target / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2027.1.1"}),
        encoding="utf-8",
    )
    (target / "installed_only.py").write_text("# keep me\n", encoding="utf-8")
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# vendor\n", encoding="utf-8")
    agent.vendor_dir = vendor

    bridge = agent.status()["bridge"]
    assert bridge["installed"] is True
    assert bridge["update_available"] is False
    with pytest.raises(agent_mod.AgentError) as excinfo:
        agent.sync_bridge(True)
    assert excinfo.value.code == "installed_newer"
    assert json.loads((target / "manifest.json").read_text(encoding="utf-8"))[
        "version"
    ] == "2027.1.1"
    assert (target / "installed_only.py").is_file()
    assert not (target / "hello.py").exists()


def test_installed_older_bridge_still_updates(tmp_path):
    agent, _ha, config, _gateway_dir = build_env(tmp_path)
    enable(agent)
    target = config / "custom_components" / "oneconnect_bridge"
    (target / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.10.0"}),
        encoding="utf-8",
    )
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "manifest.json").write_text(
        json.dumps({"domain": "oneconnect_bridge", "version": "2026.11.27"}),
        encoding="utf-8",
    )
    (vendor / "hello.py").write_text("# upgraded\n", encoding="utf-8")
    agent.vendor_dir = vendor

    assert agent.status()["bridge"]["update_available"] is True
    result = agent.sync_bridge(True)
    assert result["ok"] is True
    assert result["changed"] is True
    assert (target / "hello.py").read_text(encoding="utf-8") == "# upgraded\n"
    assert agent.status()["bridge"]["update_available"] is False


def test_disabled_mapped_opener_disappears_from_cards_but_remains_in_gateway_children(
    tmp_path,
):
    """A4：禁用/删除实体后开窗器卡消失，旧 child 仍在网关 children（可删除）。"""

    agent, _ha, config, gateway_dir = build_env(tmp_path)
    enable(agent)
    key = agent_mod.managed_child_key("5007343c0003")
    write_valid_child_material(gateway_dir, key)
    assert agent.save_mapping(ENTRY_ID, [COVER_ID])["ok"] is True

    registry_path = config / ".storage" / "core.entity_registry"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for entity in registry["data"]["entities"]:
        if entity.get("entity_id") == COVER_ID:
            entity["disabled_by"] = "user"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    assert all(item["entity_id"] != COVER_ID for item in agent.openers()["items"])
    children = agent.status()["bridge"]["entries"][0]["children"]
    assert key in [child["key"] for child in children]


def test_gateway_online_is_unknown_when_binary_sensor_is_unavailable(tmp_path):
    agent, ha, _config, _gateway_dir = build_env(tmp_path)
    sensor = "binary_sensor.zhi_kong_wang_guan_connectivity"
    ha.states[sensor] = _state(sensor, "unavailable")
    assert agent.status()["bridge"]["entries"][0]["online"] is None
    ha.states[sensor] = _state(sensor, "off")
    assert agent.status()["bridge"]["entries"][0]["online"] is False
